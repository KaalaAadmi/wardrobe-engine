"""Wardrobe catalogue: storage, Immich album sync, corrections."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

import asyncpg

from . import cutout, db, immich
from .config import get_settings
from .llm import call_stage
from .models import ATTR_FIELDS, CatalogueItem, CatalogueResult
from .prompts import blocks, untrusted

log = logging.getLogger(__name__)

PREFIX = {"top": "T", "bottom": "B", "layer": "L", "shoes": "S", "accessory": "A"}
LIVE = ("active", "pending", "out")  # statuses that still count as owned
_sync_lock = asyncio.Lock()
_cutout_lock = asyncio.Lock()


class NotFound(LookupError):
    pass


class BadRequest(ValueError):
    pass


# ---------- reading ----------

def effective(row: asyncpg.Record | dict) -> dict:
    """Model attrs with your overrides applied on top, plus bookkeeping fields."""
    r = dict(row)
    item = {"id": r["id"], **(r.get("attrs") or {}), **(r.get("overrides") or {})}
    for k in ("status", "source", "asset_id", "box", "confidence", "uncertain", "possible_same_as",
              "merged_into", "product_image", "cutout"):
        item[k] = r.get(k)
    return item


async def list_items(statuses: tuple[str, ...] = ("active",)) -> list[dict]:
    rows = await db.pool().fetch(
        "SELECT * FROM items WHERE status = ANY($1::text[]) ORDER BY left(id, 1), id", list(statuses))
    return [effective(r) for r in rows]


async def get_item(item_id: str) -> dict:
    row = await db.pool().fetchrow("SELECT * FROM items WHERE id = $1", item_id.upper())
    if not row:
        raise NotFound(f"no item {item_id}")
    return effective(row)


def item_line(i: dict) -> str:
    """One catalogue line for prompts: every field a stylist needs, nothing else."""
    fit = [f"fit {i.get('fit')}"]
    for f in ("top_length", "rise", "leg", "hem_break"):
        if i.get(f) not in (None, "n/a"):
            fit.append(f"{f} {i[f]}")
    parts = [
        i["id"],
        f"{i.get('category')}/{i.get('subtype')}",
        i.get("name", ""),
        f"{i.get('colour')} ({i.get('colour_family')}, {i.get('undertone')}"
        + (", close to skin tone" if i.get("close_to_skin_tone") else "") + ")",
        f"{i.get('pattern')}, {i.get('material')}",
        ", ".join(fit),
        f"formality {i.get('formality')}, warmth {i.get('warmth')}, weather {i.get('weather')}",
    ]
    if i.get("notes"):
        parts.append(i["notes"])
    return " | ".join(str(p) for p in parts)


def catalogue_text(items: list[dict]) -> str:
    return "\n".join(item_line(i) for i in items) or "(empty)"


def catalogue_hash(items: list[dict]) -> str:
    core = [{k: i.get(k) for k in ["id", *ATTR_FIELDS]} for i in items]
    return hashlib.sha256(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()[:16]


def catalogue_markdown(items: list[dict]) -> str:
    """Same table as the old chat version: ID | Category | Item | Colour | Fit/cut | Notes."""
    lines = ["| ID | Category | Item | Colour | Fit/cut | Notes |", "|---|---|---|---|---|---|"]
    for i in items:
        cut = [i.get("fit", "")]
        for f in ("top_length", "rise", "leg", "hem_break"):
            if i.get(f) not in (None, "n/a", "unknown"):
                cut.append(str(i[f]).replace("_", " "))
        notes = ", ".join(x for x in [i.get("pattern"), i.get("material"), f"formality {i.get('formality')}",
                                      i.get("notes")] if x and x != "unknown")
        if i.get("status") != "active":
            notes = f"[{i.get('status')}] " + notes
        cells = [i["id"], f"{i.get('category')} ({i.get('subtype')})", i.get("name", ""), i.get("colour", ""),
                 ", ".join(c for c in cut if c), notes]
        lines.append("| " + " | ".join(str(c).replace("|", "/") for c in cells) + " |")
    return "\n".join(lines)


async def existing_items_text() -> str:
    rows = await list_items(LIVE)
    owned = [f"{i['id']} | {i.get('category')} | {i.get('name')} | {i.get('colour')}" for i in rows
             if not (i["source"] == "purchase" and not i["asset_id"])]
    pending_purchases = [f"{i['id']} | {i.get('category')} | {i.get('name')} | {i.get('colour')}" for i in rows
                         if i["source"] == "purchase" and not i["asset_id"]]
    return blocks(items="\n".join(owned) or "(none yet)",
                  pending_purchases="\n".join(pending_purchases) or "(none)")


# ---------- writing ----------

async def _next_id(conn: asyncpg.Connection, category: str) -> str:
    prefix = PREFIX[category]
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('wardrobe-ids'))")
    n = await conn.fetchval(
        "SELECT coalesce(max(substring(id from 3)::int), 0) FROM items WHERE id LIKE $1", f"{prefix}-%")
    return f"{prefix}-{n + 1:03d}"


def _attrs(item: CatalogueItem) -> dict:
    return item.model_dump(include=set(ATTR_FIELDS))


def _initial_status(item: CatalogueItem) -> str:
    threshold = get_settings().auto_accept_confidence
    return "pending" if (item.confidence < threshold or item.possible_same_as) else "active"


async def insert_item(conn: asyncpg.Connection, item: CatalogueItem, *, asset_id: str | None,
                      source: str = "album", status: str | None = None, product_image: str | None = None,
                      photo_type: str | None = None) -> str:
    new_id = await _next_id(conn, item.category)
    await conn.execute(
        """INSERT INTO items (id, asset_id, box, attrs, status, source, confidence, uncertain, possible_same_as,
                              product_image, photo_type)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)""",
        new_id, asset_id, item.box, _attrs(item), status or _initial_status(item), source, item.confidence,
        item.uncertain, item.possible_same_as, product_image, photo_type)
    return new_id


# ---------- sync ----------

def _note_hash(note: str) -> str:
    return hashlib.sha256(note.encode()).hexdigest()[:16] if note else ""


async def catalogue_photo(image: bytes, owner_note: str, shop_content: dict | None = None) -> CatalogueResult:
    """Run the catalogue stage on one photo and return normalised items."""
    user = blocks(owner_note=owner_note or "(none)") + "\n\n"
    if shop_content:
        user += untrusted("SHOP_CONTENT", shop_content) + "\n\n"
    user += await existing_items_text()
    result = await call_stage("catalogue", user, CatalogueResult, role="vision", images=[image],
                              temperature=0.2)
    live_ids = {r["id"] for r in await db.pool().fetch(
        "SELECT id FROM items WHERE status = ANY($1::text[])", list(LIVE))}
    items = []
    for it in result.items:
        it = it.normalised()
        if it.possible_same_as and it.possible_same_as not in live_ids:
            it = it.model_copy(update={"possible_same_as": None})
        items.append(it)
    return result.model_copy(update={"items": items})


async def _apply_photo(asset: immich.AlbumAsset, note: str, result: CatalogueResult) -> dict[str, list[str]]:
    """Write one photo's items. Re-catalogued photos keep IDs and overrides (matched by category, in order)."""
    out: dict[str, list[str]] = {"added": [], "updated": [], "retired": []}
    async with db.pool().acquire() as conn, conn.transaction():
        old = await conn.fetch(
            "SELECT * FROM items WHERE asset_id = $1 AND status = ANY($2::text[]) ORDER BY id",
            asset.id, list(LIVE))
        by_cat: dict[str, list[asyncpg.Record]] = {}
        for r in old:
            by_cat.setdefault(r["attrs"]["category"], []).append(r)
        for it in result.items:
            match = by_cat.get(it.category, [])
            if match:
                r = match.pop(0)
                await conn.execute(
                    """UPDATE items SET attrs=$2, box=$3, confidence=$4, uncertain=$5, updated_at=now(),
                           cutout=CASE WHEN cutout_forced THEN 'use_crop' ELSE 'none' END
                       WHERE id=$1""", r["id"], _attrs(it), it.box, it.confidence, it.uncertain)
                out["updated"].append(r["id"])
            else:
                out["added"].append(await insert_item(conn, it, asset_id=asset.id))
        for leftovers in by_cat.values():
            for r in leftovers:
                await conn.execute("UPDATE items SET status='retired', updated_at=now() WHERE id=$1", r["id"])
                out["retired"].append(r["id"])
        await conn.execute(
            """INSERT INTO album_assets (asset_id, checksum, note_hash, photo_type, last_seen, catalogued_at)
               VALUES ($1,$2,$3,$4,now(),now())
               ON CONFLICT (asset_id) DO UPDATE SET checksum=$2, note_hash=$3, photo_type=$4,
                   last_seen=now(), catalogued_at=now()""",
            asset.id, asset.checksum, _note_hash(note), result.photo_type)
    return out


async def sync(regenerate_gaps: bool = True) -> dict[str, Any]:
    """Diff the Immich album against the catalogue and catalogue anything new or changed."""
    if _sync_lock.locked():
        return {"status": "already_running"}
    async with _sync_lock:
        assets = await immich.list_album()
        known = {r["asset_id"]: r for r in await db.pool().fetch("SELECT * FROM album_assets")}
        seen = {a.id for a in assets}
        summary: dict[str, Any] = {"status": "ok", "photos": len(assets), "added": [], "updated": [],
                                   "retired": [], "errors": []}

        # Photos removed from the album: their items are gone from the wardrobe.
        removed = [aid for aid in known if aid not in seen]
        if removed:
            async with db.pool().acquire() as conn, conn.transaction():
                rows = await conn.fetch(
                    """UPDATE items SET status='retired', updated_at=now()
                       WHERE asset_id = ANY($1::text[]) AND status = ANY($2::text[]) RETURNING id""",
                    removed, list(LIVE))
                summary["retired"] += [r["id"] for r in rows]
                await conn.execute("DELETE FROM album_assets WHERE asset_id = ANY($1::text[])", removed)

        # Notes: use the album listing when it carries them, otherwise ask per asset.
        sem = asyncio.Semaphore(8)

        async def note_for(a: immich.AlbumAsset) -> str:
            if a.has_exif:  # v3 search results carry exifInfo, so no extra call per photo
                return a.description
            async with sem:
                try:
                    return await immich.asset_description(a.id)
                except Exception as e:  # noqa: BLE001 - a missing note shouldn't stop the sync
                    log.warning("couldn't read description for %s: %s", a.id, e)
                    return ""

        notes = dict(zip([a.id for a in assets], await asyncio.gather(*(note_for(a) for a in assets)), strict=True))

        todo = []
        for a in assets:
            k = known.get(a.id)
            if k is None or k["checksum"] != a.checksum or k["note_hash"] != _note_hash(notes[a.id]) \
                    or k["catalogued_at"] is None:
                todo.append(a)
        await db.pool().execute("UPDATE album_assets SET last_seen=now() WHERE asset_id = ANY($1::text[])",
                                list(seen))

        for a in todo:  # sequential on purpose: each call sees the items catalogued before it
            try:
                img = await immich.preview(a.id, a.checksum)
                result = await catalogue_photo(img, notes[a.id])
                changes = await _apply_photo(a, notes[a.id], result)
                for k in ("added", "updated", "retired"):
                    summary[k] += changes[k]
            except Exception as e:  # noqa: BLE001 - record and retry this photo next sync
                log.exception("cataloguing %s failed", a.id)
                summary["errors"].append({"asset_id": a.id, "error": str(e)[:300]})

        summary["pending"] = await list_items(("pending",))
        summary["fit_unknown"] = [
            i["id"] for i in await list_items(("active",))
            if i["id"] in summary["added"] and (
                (i["category"] in ("top", "layer") and i.get("top_length") == "unknown")
                or (i["category"] == "bottom" and "unknown" in (i.get("rise"), i.get("leg"))))
        ]
        changed = bool(summary["added"] or summary["updated"] or summary["retired"])
        summary["changed"] = changed
        if changed and regenerate_gaps:
            from . import gaps  # local import: gaps depends on this module
            try:
                summary["gaps"] = await gaps.current()
            except Exception as e:  # noqa: BLE001
                log.warning("gap analysis failed after sync: %s", e)
                summary["gaps_error"] = str(e)[:300]
        return summary


async def make_cutouts() -> None:
    """Cut out whatever has none yet: new and edited photos, older items, earlier failures.

    Run after a sync has reported, because the model takes a while per item."""
    async with _cutout_lock:
        try:
            for i in await list_items(LIVE):
                if i["cutout"] == "none":
                    await cutout.make(i)
        finally:
            await cutout.close()


# ---------- corrections ----------

async def update_item(item_id: str, overrides: dict | None = None, status: str | None = None) -> dict:
    """Apply corrections (always win over the model) and/or change status (active|out|retired)."""
    item = await get_item(item_id)
    async with db.pool().acquire() as conn, conn.transaction():
        if overrides:
            bad = set(overrides) - set(ATTR_FIELDS)
            if bad:
                raise BadRequest(f"unknown fields: {', '.join(sorted(bad))}")
            # Run the merged item through the model's normaliser so "Navy blue" -> navy etc.
            merged = {**{k: item.get(k) for k in ATTR_FIELDS}, **overrides}
            norm = CatalogueItem.model_validate(merged).model_dump(include=set(overrides))
            await conn.execute("UPDATE items SET overrides = overrides || $2, updated_at=now() WHERE id=$1",
                               item["id"], norm)
        if status:
            status = {"back": "active", "in": "active"}.get(status, status)
            if status not in ("active", "out", "retired"):
                raise BadRequest("status must be active, out or retired")
            if item["status"] == "pending" and status == "out":
                raise BadRequest("resolve the pending item first")
            await conn.execute("UPDATE items SET status=$2, updated_at=now() WHERE id=$1", item["id"], status)
    return await get_item(item["id"])


async def resolve(item_id: str, action: str, target: str | None = None) -> dict:
    """Settle a pending item.

    accept   -> active, keep as its own item
    same     -> it's the same physical piece as `target` (default: possible_same_as)
    discard  -> not clothing / not mine; retire it
    """
    item = await get_item(item_id)
    if item["status"] != "pending":
        raise BadRequest(f"{item['id']} isn't pending (status {item['status']})")
    async with db.pool().acquire() as conn, conn.transaction():
        if action in ("accept", "separate"):
            await conn.execute("UPDATE items SET status='active', possible_same_as=NULL, updated_at=now() WHERE id=$1",
                               item["id"])
            return await get_item(item["id"])
        if action == "discard":
            await conn.execute("UPDATE items SET status='retired', updated_at=now() WHERE id=$1", item["id"])
            return await get_item(item["id"])
        if action != "same":
            raise BadRequest("action must be accept, same or discard")
        tgt_id = (target or item.get("possible_same_as") or "").upper()
        tgt = await conn.fetchrow("SELECT * FROM items WHERE id=$1", tgt_id)
        if not tgt or tgt["status"] not in LIVE:
            raise BadRequest(f"target {tgt_id or '(none)'} isn't a current item")
        if tgt["source"] == "purchase" and not tgt["asset_id"]:
            # First real photo of something you bought: the purchase item takes over this photo.
            row = await conn.fetchrow("SELECT * FROM items WHERE id=$1", item["id"])
            await conn.execute(
                """UPDATE items SET asset_id=$2, box=$3, attrs=$4, confidence=$5, uncertain=$6, status='active',
                       cutout_forced = cutout_forced OR $7,
                       cutout = CASE WHEN cutout_forced OR $7 THEN 'use_crop' ELSE 'none' END,
                       updated_at=now() WHERE id=$1""",
                tgt_id, row["asset_id"], row["box"], row["attrs"], row["confidence"], row["uncertain"],
                row["cutout_forced"])
        await conn.execute(
            "UPDATE items SET status='merged', merged_into=$2, possible_same_as=NULL, updated_at=now() WHERE id=$1",
            item["id"], tgt_id)
    return await get_item(tgt_id)
