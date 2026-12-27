"""Outfit generator: weather + catalogue -> 3-5 validated, ranked outfits (+ collages)."""
from __future__ import annotations

import logging
import uuid
from datetime import date

from PIL import Image

from . import catalogue, cutout, db
from .config import get_settings
from .imaging import flatlay
from .llm import call_stage
from .models import Outfit, OutfitsResult
from .prompts import blocks
from .weather import forecast, geocode, resolve_window, season

log = logging.getLogger(__name__)

SLOT_CATEGORIES = {
    "top": {"top"},
    "layers": {"layer", "top"},  # a knit over a tee is a top used as a layer
    "bottom": {"bottom"},
    "shoes": {"shoes"},
    "accessories": {"accessory"},
}


def validate(outfit: Outfit, catalogue_by_id: dict[str, dict]) -> list[str]:
    """Problems with an outfit, empty if it's usable."""
    errs: list[str] = []
    for slot in ("top", "bottom", "shoes"):
        if getattr(outfit, slot) is None and not outfit.needs:
            errs.append(f"{slot} is empty and nothing is listed in needs")
    seen: set[str] = set()
    for slot, cats in SLOT_CATEGORIES.items():
        val = getattr(outfit, slot)
        for iid in (val if isinstance(val, list) else [val]):
            if iid is None:
                continue
            item = catalogue_by_id.get(iid)
            if item is None:
                errs.append(f"{iid} ({slot}) is not in the catalogue")
            elif item["category"] not in cats:
                errs.append(f"{iid} is a {item['category']}, can't go in {slot}")
            if iid in seen:
                errs.append(f"{iid} is used twice")
            seen.add(iid)
    return errs


def _check(result: OutfitsResult, by_id: dict[str, dict],
           shown: set[frozenset[str]] | None = None) -> tuple[list[Outfit], list[str]]:
    """`shown` (for "another set") holds combinations that must not come back."""
    good, problems = [], []
    seen = set(shown or ())
    for o in result.outfits:
        errs = validate(o, by_id)
        combo = frozenset(o.item_ids())
        if shown is not None and not errs:
            if not combo or combo in seen:
                errs.append("that combination has already been shown")
            seen.add(combo)
        if errs:
            problems.append(f"outfit '{o.name}': " + "; ".join(errs))
        else:
            good.append(o)
    return good, problems


async def _recently_worn() -> list[str]:
    rows = await db.pool().fetch(
        "SELECT DISTINCT unnest(item_ids) AS id FROM wear_log WHERE worn_on > current_date - 7")
    return [r["id"] for r in rows]


async def generate(occasion: str, location: str | None = None, when: str | None = None,
                   day: str | None = None, start: str | None = None, end: str | None = None,
                   collages: int = 2, source: str = "chat") -> dict:
    place = await geocode(location)
    window = resolve_window(when, day, start, end, place.timezone)
    wx = await forecast(place, window)
    asked = {"occasion": occasion, "location": place.name, "when": when, "date": day, "start": start, "end": end,
             "window": window.label(), "season": season(window.day, place.lat)}
    return await _suggest(asked, wx, source, collages)


async def another(set_id: int, source: str | None = None, collages: int = 2) -> dict:
    """A new set for the same request and weather, repeating nothing shown anywhere in that chain."""
    prev = await db.pool().fetchrow("SELECT * FROM outfit_sets WHERE id=$1", set_id)
    if not prev:
        raise catalogue.NotFound(f"no outfit set {set_id}")
    rows = await db.pool().fetch(
        """WITH RECURSIVE up AS (
               SELECT id, previous_set_id FROM outfit_sets WHERE id = $1
               UNION ALL SELECT s.id, s.previous_set_id FROM outfit_sets s JOIN up ON s.id = up.previous_set_id),
           family AS (
               SELECT id FROM up WHERE previous_set_id IS NULL
               UNION ALL SELECT s.id FROM outfit_sets s JOIN family f ON s.previous_set_id = f.id)
           SELECT item_ids FROM outfit_suggestions WHERE set_id IN (SELECT id FROM family)""", set_id)
    shown = {frozenset(r["item_ids"]) for r in rows}
    return await _suggest(prev["request"], prev["weather"], source or prev["source"], collages,
                          previous=set_id, shown=shown)


async def _suggest(asked: dict, wx: dict, source: str, collages: int, previous: int | None = None,
                   shown: set[frozenset[str]] | None = None) -> dict:
    items = await catalogue.list_items(("active",))
    if not items:
        raise catalogue.BadRequest("catalogue is empty — sync the album first")
    by_id = {i["id"]: i for i in items}
    request = {"occasion": asked["occasion"], "location": asked["location"], "when": asked["window"]}
    user = blocks(request=request, weather=wx, season=asked["season"],
                  catalogue=catalogue.catalogue_text(items), recently_worn=", ".join(await _recently_worn()) or None,
                  already_shown_do_not_repeat="\n".join(sorted(" + ".join(sorted(c)) for c in shown)) if shown else None)

    result = await call_stage("outfits", user, OutfitsResult, role="text", temperature=0.6)
    good, problems = _check(result, by_id, shown)
    if problems and len(good) < 3:
        log.info("outfits: %d invalid, asking for a fix: %s", len(problems), problems)
        fix = user + "\n\nYOUR_PREVIOUS_ANSWER_HAD_ERRORS:\n" + "\n".join(problems) + \
            "\nUse only IDs from CATALOGUE, in the right slots. Return the full list again."
        retry = await call_stage("outfits", fix, OutfitsResult, role="text", temperature=0.4)
        retry_good, retry_problems = _check(retry, by_id, shown)
        if len(retry_good) >= len(good):
            result, good, problems = retry, retry_good, retry_problems
    good.sort(key=lambda o: o.rank)
    good = good[:5]
    for n, o in enumerate(good, 1):
        o.rank = n

    out = {
        "request": request,
        "weather": wx,
        "outfits": [{**o.model_dump(), "items": {i: _label(by_id[i]) for i in o.item_ids()},
                     "item_ids": o.item_ids(), "collage": None} for o in good],
        "rejected": [r.model_dump() for r in result.rejected],
        "dropped": problems,
        "collages": [],
    }
    files: list[str | None] = [None] * len(good)
    for n, o in enumerate(good[:collages]):
        try:
            files[n] = await make_collage(o, by_id)
            url = out["outfits"][n]["collage"] = collage_url(files[n])
            out["collages"].append(url)
        except Exception as e:  # noqa: BLE001 - collage is a nice-to-have
            log.warning("collage for outfit %d failed: %s", o.rank, e)

    async with db.pool().acquire() as conn, conn.transaction():
        out["set_id"] = await conn.fetchval(
            "INSERT INTO outfit_sets (request, weather, source, previous_set_id) VALUES ($1,$2,$3,$4) RETURNING id",
            asked, wx, source, previous)
        for o, name, shown_outfit in zip(good, files, out["outfits"], strict=True):
            shown_outfit["suggestion_id"] = await conn.fetchval(
                """INSERT INTO outfit_suggestions (set_id, rank, outfit, item_ids, collage)
                   VALUES ($1,$2,$3,$4,$5) RETURNING id""",
                out["set_id"], o.rank, o.model_dump(), o.item_ids(), name)
    if previous and not good:
        out["text"] = (f"Nothing new to show for {asked['occasion']}: I couldn't put together an outfit from your "
                       "wardrobe that you haven't already seen.")
    else:
        out["text"] = render(out)
    return out


async def history(limit: int) -> dict:
    sets = await db.pool().fetch("SELECT * FROM outfit_sets ORDER BY id DESC LIMIT $1", limit)
    rows = await db.pool().fetch("SELECT * FROM outfit_suggestions WHERE set_id = ANY($1::int[]) ORDER BY rank",
                                 [s["id"] for s in sets])
    return {"sets": [{
        "id": s["id"], "created_at": s["created_at"].isoformat(), "request": s["request"], "source": s["source"],
        "previous_set_id": s["previous_set_id"],
        "suggestions": [{"id": r["id"], "rank": r["rank"], "name": r["outfit"]["name"], "item_ids": r["item_ids"],
                         "has_collage": r["collage"] is not None,
                         "chosen_at": r["chosen_at"] and r["chosen_at"].isoformat()}
                        for r in rows if r["set_id"] == s["id"]],
    } for s in sets]}


def _label(i: dict) -> str:
    return f"{i['id']} {i.get('name', '')}".strip()


async def make_collage(o: Outfit, by_id: dict[str, dict]) -> str:
    """Save the flat-lay in the collage folder; returns its file name."""
    pieces = []
    slots = [("top", [o.top]), ("layer", o.layers), ("bottom", [o.bottom]), ("shoes", [o.shoes]),
             ("accessory", o.accessories)]
    for slot, ids in slots:
        for iid in filter(None, ids):
            path = await cutout.good(by_id[iid])
            img = Image.open(path) if path else await cutout.item_image(by_id[iid])
            if img is not None:
                pieces.append((slot, img, path is not None))
    st = get_settings()
    png = flatlay(pieces, st.collage_background, label=o.name if st.collage_labels else "")
    d = st.cache_dir / "collages"
    d.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex[:12]}.png"
    (d / name).write_bytes(png)
    return name


def collage_url(name: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/files/collages/{name}"


def render(out: dict) -> str:
    """Chat text in the original Wardrobe Engine format."""
    wx = out["weather"]
    if wx.get("source") == "seasonal_normals":
        wline = wx["normals"]
    else:
        wline = (f"{wx['temp_c']['min']}–{wx['temp_c']['max']}°C (feels {wx['feels_like_min_c']}°C), "
                 f"rain {wx['rain_probability_max_pct']}%, wind {wx['wind_max_kmh']} km/h")
    r = out["request"]
    lines = [f"**{r['occasion']}** · {r['location']} · {r['when']}", f"_{wline}_", ""]
    for o in out["outfits"]:
        it = o["items"]
        parts = []
        if o["top"]:
            parts.append(f"Top: {it[o['top']]}")
        if o["bottom"]:
            parts.append(f"Bottom: {it[o['bottom']]}")
        if o["shoes"]:
            parts.append(f"Shoes: {it[o['shoes']]}")
        if o["layers"]:
            parts.append("Layer: " + " → ".join(it[x] for x in o["layers"]))
        if o["accessories"]:
            parts.append("Extras: " + ", ".join(it[x] for x in o["accessories"]))
        title = f"**{o['rank']}. {o['name']}**" + (f" — needs {', '.join(o['needs'])}" if o["needs"] else "")
        lines += [title, " / ".join(parts)]
        if o["styling"]:
            lines.append(f"Styling: {o['styling']}")
        lines += [f"**Why it works:** {o['why']}", f"**Occasion/weather fit:** {o['conditions']}", ""]
    if out["rejected"]:
        lines.append("**Left out:** " + "; ".join(f"{x['idea']} — {x['reason']}" for x in out["rejected"]))
    if not out["outfits"]:
        lines.append("No valid outfits came back. Try again, or check the catalogue.")
    return "\n".join(lines).strip()


async def log_wear(item_ids: list[str] | None, occasion: str | None = None, day: str | None = None,
                   suggestion_id: int | None = None) -> dict:
    if suggestion_id is not None:
        suggestion = await db.pool().fetchrow("SELECT item_ids FROM outfit_suggestions WHERE id=$1", suggestion_id)
        if not suggestion:
            raise catalogue.NotFound(f"no suggestion {suggestion_id}")
        item_ids = item_ids or suggestion["item_ids"]
    if not item_ids:
        raise catalogue.BadRequest("send item_ids or a suggestion_id")
    ids = [i.upper() for i in item_ids]
    known = {r["id"] for r in await db.pool().fetch("SELECT id FROM items WHERE id = ANY($1::text[])", ids)}
    missing = [i for i in ids if i not in known]
    if missing:
        raise catalogue.BadRequest(f"unknown items: {', '.join(missing)}")
    worn = date.fromisoformat(day) if day else date.today()
    async with db.pool().acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "INSERT INTO wear_log (worn_on, item_ids, occasion) VALUES ($1, $2, $3) RETURNING id, worn_on",
            worn, ids, occasion)
        if suggestion_id is not None:
            await conn.execute("UPDATE outfit_suggestions SET chosen_at=now() WHERE id=$1", suggestion_id)
    return {"id": row["id"], "worn_on": row["worn_on"].isoformat(), "item_ids": ids}
