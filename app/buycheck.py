"""Buy or skip: local first pass, cloud second opinion on request, and the 'bought' follow-up."""
from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path

from . import catalogue, db, fetcher, gaps, safefetch
from .config import get_settings
from .imaging import to_jpeg
from .llm import call_stage
from .models import BuyResult, ReviewResult
from .prompts import blocks, untrusted

log = logging.getLogger(__name__)
_review_lock = asyncio.Lock()  # a double tap must not pay for two reviews

NEED_IMAGES = ("Couldn't read that page{why}. Send me screenshots of the colours you're considering "
               "(one per colour) and I'll judge those.")
BLOCKED = "I won't fetch that link ({why}). Send me screenshots of the colours instead."


def _label(text: str | None, cap: int = 60) -> str:
    """Shop-supplied short strings (colour names): one line, capped."""
    return " ".join(str(text or "").split())[:cap] or "as shown"


def check_pairs(first: BuyResult, by_id: dict[str, dict]) -> dict:
    """Keep only pairs whose IDs exist; the count is what the verdict is judged on."""
    kept, dropped = [], []
    for p in first.pairs:
        bad = [i for i in p.items if i != "NEW" and i not in by_id]
        if bad or "NEW" not in p.items:
            dropped.append({"items": p.items, "why": f"unknown IDs {bad}" if bad else "candidate not in outfit"})
        else:
            kept.append(p)
    first.pairs = kept
    notes = []
    for field in ("redundant_with", "beats_it"):
        iid = getattr(first, field)
        if iid and iid not in by_id:
            setattr(first, field, None)
            notes.append(f"{field} {iid} isn't in the catalogue; ignored")
    if first.redundant_with and by_id[first.redundant_with].get("colour_family") == "white":
        notes.append(f"redundancy with white item {first.redundant_with} ignored (whites are exempt)")
        first.redundant_with = None
    return {"valid_pairs": len(kept), "dropped": dropped, "notes": notes}


async def _gather_images(fp: fetcher.FetchedProduct | None, image_urls: list[str], images_b64: list[str],
                         notes: list[str]):
    """Return (colourways for the prompt, jpeg bytes in the same order). Every URL goes through the guard."""
    s = get_settings()
    cap = min(s.max_candidate_images, s.max_images_per_call)
    colourways: list[dict] = []
    images: list[bytes] = []

    async def add(data: bytes, entry: dict):
        if len(images) >= cap:
            return
        images.append(to_jpeg(data, max_side=1024))
        colourways.append({**entry, "image_index": len(images) - 1})

    for n, b64 in enumerate(images_b64, 1):  # your own photos/screenshots first: they're what you're looking at
        await add(base64.b64decode(b64.split(",")[-1]), {"colour_name": f"as shown in your photo {n}", "in_stock": None})
    for n, u in enumerate(image_urls, 1):  # Discord CDN URLs too: same guard as everything else
        try:
            await add(await safefetch.fetch_image(u), {"colour_name": f"as shown in your photo {len(images_b64) + n}",
                                                       "in_stock": None})
        except (safefetch.FetchBlocked, safefetch.FetchFailed) as e:
            notes.append(f"photo {len(images_b64) + n} skipped: {e}")
        except Exception as e:  # noqa: BLE001 - not an image, etc.
            notes.append(f"photo {len(images_b64) + n} skipped: {e}")
    if fp:
        for cw in fp.colourways:
            entry = {"colour_name": _label(cw.colour_name), "in_stock": cw.in_stock}
            if cw.image_url and len(images) < cap:
                try:
                    await add(await safefetch.fetch_image(cw.image_url), entry)
                    continue
                except Exception as e:  # noqa: BLE001 - blocked, failed or not an image
                    log.warning("colourway image %s skipped: %s", cw.image_url, e)
            colourways.append({**entry, "image_index": None})
    return colourways, images


async def check(url: str | None = None, image_urls: list[str] | None = None,
                images_b64: list[str] | None = None, note: str | None = None) -> dict:
    image_urls, images_b64 = image_urls or [], images_b64 or []
    if not (url or image_urls or images_b64):
        raise catalogue.BadRequest("send a link, a photo, or both")
    fp = await fetcher.fetch_product(url) if url else None
    notes: list[str] = []
    colourways, images = await _gather_images(fp, image_urls, images_b64, notes)
    if not images:
        if fp and fp.status == "blocked":
            return {"status": "blocked", "text": BLOCKED.format(why=fp.error), "notes": notes}
        why = f" ({fp.error})" if fp and fp.error else ""
        return {"status": "need_images", "text": NEED_IMAGES.format(why=why), "notes": notes}

    if fp and any(c["image_index"] is None for c in colourways):
        fetch_status = "partial"
    elif fp:
        fetch_status = fp.status
    else:
        fetch_status = "complete"
    product = (fp.product if fp else {}) or {}
    candidate = {
        "source": "link" if url else "photo",
        "colourways": colourways,
        "fetch_status": fetch_status,
        "my_note": note or "",
    }
    items = await catalogue.list_items(("active", "out"))
    by_id = {i["id"]: i for i in items}
    try:
        gap_report = await gaps.current()
        gap_block = [{"gap": g["gap"], "buy": g["buy"]} for g in gap_report.get("gaps", [])]
    except Exception as e:  # noqa: BLE001 - verdict still works without gaps
        log.warning("gaps unavailable for buy-check: %s", e)
        gap_block = None
    base = blocks(candidate=candidate) + "\n\n" + untrusted("SHOP_CONTENT", product or "(none: judged from photos)") + \
        "\n\n" + blocks(catalogue=catalogue.catalogue_text(items), gaps=gap_block) + \
        "\n\nIMAGES: attached in colourway order (image_index 0 is the first image)."

    first = await call_stage("buy_or_skip", base, BuyResult, role="vision", images=images, temperature=0.3)
    pairs_check = check_pairs(first, by_id)

    review_input = base + "\n\n" + blocks(first_pass=first.model_dump(), pairs_check=pairs_check)

    row = await db.pool().fetchrow(
        """INSERT INTO buy_checks (url, note, product, colourways, first_pass, review_input)
           VALUES ($1,$2,$3,$4,$5,$6) RETURNING id""",
        url, note, product, colourways, first.model_dump(), review_input)
    check_id = row["id"]
    d = get_settings().cache_dir / "buy"
    d.mkdir(parents=True, exist_ok=True)
    paths = []
    for n, img in enumerate(images):
        p = d / f"{check_id}-{n}.jpg"
        p.write_bytes(img)
        paths.append(str(p))
    await db.pool().execute("UPDATE buy_checks SET images=$2 WHERE id=$1", check_id, paths)

    out = {
        "status": "ok",
        "id": check_id,
        "candidate": {**candidate, "product": product},
        "notes": notes,
        "first_pass": first.model_dump(),
        "pairs_check": pairs_check,
        "review": None,
        "second_opinion": "available",
    }
    out["text"] = render(out, by_id)
    return out


def _lab(iid: str | None, by_id: dict[str, dict]) -> str:
    if not iid:
        return ""
    if iid == "NEW":
        return "NEW"
    i = by_id.get(iid)
    return f"{iid} {i.get('name', '')}".strip() if i else iid


def render(out: dict, by_id: dict[str, dict]) -> str:
    f = out["first_pass"]
    verdict = f["verdict"].replace("_", " ")
    head = f"**Verdict: {verdict}" + (f" {f['condition']}" if f["verdict"] == "BUY_ONLY_IF" and f["condition"] else "") + "**"
    pick = f["colourway"].get("pick")
    if out["candidate"]["source"] == "link":
        head += f" · get the **{pick}**" if pick else " · none of the colours work on you"
    lines = [head, f["reason"]]
    for d in f["decided_by"]:
        lines.append(f"· {d['check'].replace('_', ' ').capitalize()}: {d['finding']}")
    ranked = [c for c in f["colourway"].get("ranked", []) if len(f["colourway"].get("ranked", [])) > 1]
    if ranked:
        lines.append("Colours: " + "; ".join(f"{'✓' if c['works'] else '✗'} {c['colour']}"
                                             + (f" ({c['note']})" if c["note"] else "") for c in ranked))
    pc = out["pairs_check"]
    if f["pairs"]:
        lines.append(f"Pairs ({pc['valid_pairs']}): " + "; ".join(
            " + ".join(_lab(i, by_id) for i in p["items"]) + (f" ({p['occasion']})" if p["occasion"] else "")
            for p in f["pairs"][:5]))
    if f.get("redundant_with"):
        lines.append(f"Already own: {_lab(f['redundant_with'], by_id)}")
    if f.get("fills_gap"):
        lines.append(f"Fills gap: {f['fills_gap']}")
    if f["verdict"] == "SKIP":
        if f.get("beats_it"):
            lines.append(f"What you own that beats it: {_lab(f['beats_it'], by_id)}")
        if f.get("buy_instead"):
            lines.append(f"Buy instead: {f['buy_instead']}")
    elif f.get("buy_instead"):
        lines.append(f"Look for: {f['buy_instead']}")
    if f.get("unassessed_colours"):
        lines.append("Couldn't see: " + ", ".join(f["unassessed_colours"]))
    lines += ["", "_Second opinion available if you ask._"]
    return "\n".join(lines).strip()


def render_review(r: dict) -> str:
    if r["agree"]:
        return f"**Second opinion: agrees.** {r['reason']}"
    rv = r["verdict"].replace("_", " ") + (f" {r['condition']}" if r["verdict"] == "BUY_ONLY_IF" and r["condition"] else "")
    lines = [f"**Second opinion disagrees → {rv}**" + (f" · {r['colourway']}" if r.get("colourway") else ""),
             r["reason"], *[f"· {c}" for c in r["corrections"]], "You're the tiebreaker."]
    return "\n".join(lines)


async def second_opinion(check_id: int, again: bool = False) -> dict:
    """The cloud review of a stored check. The latest stored one is returned unless `again`."""
    async with _review_lock:
        check_row = await db.pool().fetchrow("SELECT * FROM buy_checks WHERE id=$1", check_id)
        if not check_row:
            raise catalogue.NotFound(f"no buy check {check_id}")
        row = None if again else await db.pool().fetchrow(
            "SELECT requested_at, review FROM second_opinions WHERE check_id=$1 ORDER BY id DESC LIMIT 1", check_id)
        if row is None:
            paths = [Path(p) for p in check_row["images"]]
            if not check_row["review_input"] or not paths or not all(p.exists() for p in paths):
                raise catalogue.BadRequest("that check's inputs weren't kept; run the buy-check again")
            review = (await call_stage("buy_review", check_row["review_input"], ReviewResult, role="review",
                                       images=[p.read_bytes() for p in paths], temperature=0.2)).model_dump()
            async with db.pool().acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    "INSERT INTO second_opinions (check_id, review) VALUES ($1,$2) RETURNING requested_at, review",
                    check_id, review)
                await conn.execute("UPDATE buy_checks SET review=$2 WHERE id=$1", check_id, review)
    return {"id": check_id, "requested_at": row["requested_at"].isoformat(), "review": row["review"],
            "text": render_review(row["review"])}


async def decide(check_id: int, decision: str, colour: str | None = None) -> dict:
    """Record bought/skipped. Bought adds the item to the catalogue straight away (source=purchase)."""
    if decision not in ("bought", "skipped"):
        raise catalogue.BadRequest("decision must be bought or skipped")
    row = await db.pool().fetchrow("SELECT * FROM buy_checks WHERE id=$1", check_id)
    if not row:
        raise catalogue.NotFound(f"no buy check {check_id}")
    if row["decision"] == "bought" and row["item_id"]:
        return {"decision": "bought", "item": await catalogue.get_item(row["item_id"])}
    if decision == "skipped":
        await db.pool().execute("UPDATE buy_checks SET decision='skipped' WHERE id=$1", check_id)
        return {"decision": "skipped"}

    cws = row["colourways"] or []
    first, review = row["first_pass"] or {}, row["review"] or {}
    wanted = colour or (review.get("colourway") if review and not review.get("agree") else None) \
        or (first.get("colourway") or {}).get("pick")
    idx = None
    if wanted:
        for c in cws:
            if c["image_index"] is not None and wanted.lower() in c["colour_name"].lower():
                idx = c["image_index"]
                break
    if idx is None:
        idx = next((c["image_index"] for c in cws if c["image_index"] is not None), None)
    if idx is None or idx >= len(row["images"]):
        raise catalogue.BadRequest("no image stored for that check")
    img_path = Path(row["images"][idx])
    product = row["product"] or {}
    # OWNER_NOTE is ground truth, so it carries only what you chose; the shop's words go in a fenced block.
    note = ("I bought this" + (f", in the colour labelled \"{_label(wanted, 40)}\"" if wanted else "")
            + ". This is the shop's product shot: leave top_length and hem_break unknown."
            " If a person is wearing it, photo_type is on_body.")
    shop = {k: product[k] for k in ("name", "brand", "material", "description") if product.get(k)}
    result = await catalogue.catalogue_photo(img_path.read_bytes(), note, shop_content=shop or None)
    if not result.items:
        raise catalogue.BadRequest("couldn't identify the item in the product image")
    best = max(result.items, key=lambda i: i.confidence).model_copy(update={"possible_same_as": None, "box": None})
    async with db.pool().acquire() as conn, conn.transaction():
        new_id = await catalogue.insert_item(conn, best, asset_id=None, source="purchase", status="active",
                                             product_image=str(img_path), photo_type=result.photo_type)
        await conn.execute("UPDATE buy_checks SET decision='bought', item_id=$2 WHERE id=$1", check_id, new_id)
    return {"decision": "bought", "item": await catalogue.get_item(new_id),
            "text": f"Added as {new_id}. Add a photo of it to the wardrobe album and I'll link it on the next sync."}


async def history(limit: int) -> dict:
    """Past checks, newest first. No images and no full model output."""
    checks = await db.pool().fetch("SELECT * FROM buy_checks ORDER BY id DESC LIMIT $1", limit)
    opinions = await db.pool().fetch(
        "SELECT check_id, requested_at, review FROM second_opinions WHERE check_id = ANY($1::int[]) ORDER BY id",
        [c["id"] for c in checks])
    return {"checks": [{
        "id": c["id"], "created_at": c["created_at"].isoformat(), "url": c["url"], "note": c["note"],
        "product_name": (c["product"] or {}).get("name"), "first_verdict": (c["first_pass"] or {}).get("verdict"),
        "second_opinions": [{"requested_at": o["requested_at"].isoformat(), "verdict": o["review"].get("verdict"),
                             "agree": o["review"].get("agree")} for o in opinions if o["check_id"] == c["id"]],
        "decision": c["decision"], "item_id": c["item_id"],
    } for c in checks]}
