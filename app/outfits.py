"""Outfit generator: weather + catalogue -> 3-5 validated, ranked outfits (+ collages)."""
from __future__ import annotations

import logging
import uuid
from datetime import date
from pathlib import Path

from PIL import Image

from . import catalogue, db, immich
from .config import get_settings
from .imaging import collage, crop_box, open_image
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


def _check(result: OutfitsResult, by_id: dict[str, dict]) -> tuple[list[Outfit], list[str]]:
    good, problems = [], []
    for o in result.outfits:
        errs = validate(o, by_id)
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
                   collages: int = 2) -> dict:
    place = await geocode(location)
    window = resolve_window(when, day, start, end, place.timezone)
    wx = await forecast(place, window)
    items = await catalogue.list_items(("active",))
    if not items:
        raise catalogue.BadRequest("catalogue is empty — sync the album first")
    by_id = {i["id"]: i for i in items}
    request = {"occasion": occasion, "location": place.name, "when": window.label()}
    user = blocks(request=request, weather=wx, season=season(window.day, place.lat),
                  catalogue=catalogue.catalogue_text(items), recently_worn=", ".join(await _recently_worn()) or None)

    result = await call_stage("outfits", user, OutfitsResult, role="text", temperature=0.6)
    good, problems = _check(result, by_id)
    if problems and len(good) < 3:
        log.info("outfits: %d invalid, asking for a fix: %s", len(problems), problems)
        fix = user + "\n\nYOUR_PREVIOUS_ANSWER_HAD_ERRORS:\n" + "\n".join(problems) + \
            "\nUse only IDs from CATALOGUE, in the right slots. Return the full list again."
        result = await call_stage("outfits", fix, OutfitsResult, role="text", temperature=0.4)
        good, problems = _check(result, by_id)
    good.sort(key=lambda o: o.rank)
    good = good[:5]
    for n, o in enumerate(good, 1):
        o.rank = n

    out = {
        "request": request,
        "weather": wx,
        "outfits": [{**o.model_dump(), "items": {i: _label(by_id[i]) for i in o.item_ids()}} for o in good],
        "rejected": [r.model_dump() for r in result.rejected],
        "dropped": problems,
        "collages": [],
    }
    for o in good[:collages]:
        try:
            out["collages"].append(await make_collage(o, by_id))
        except Exception as e:  # noqa: BLE001 - collage is a nice-to-have
            log.warning("collage for outfit %d failed: %s", o.rank, e)
    out["text"] = render(out)
    return out


def _label(i: dict) -> str:
    return f"{i['id']} {i.get('name', '')}".strip()


async def item_image(i: dict) -> Image.Image | None:
    if i.get("asset_id"):
        checksum = await db.pool().fetchval("SELECT checksum FROM album_assets WHERE asset_id=$1", i["asset_id"])
        data = await immich.preview(i["asset_id"], checksum or "")
        return crop_box(open_image(data), i.get("box"))
    if i.get("product_image") and Path(i["product_image"]).exists():
        return open_image(Path(i["product_image"]).read_bytes())
    return None


async def make_collage(o: Outfit, by_id: dict[str, dict]) -> str:
    tiles = []
    for iid in o.item_ids():
        img = await item_image(by_id[iid])
        if img is not None:
            tiles.append((img, _label(by_id[iid])))
    png = collage(tiles, title=f"{o.rank}. {o.name}")
    d = get_settings().cache_dir / "collages"
    d.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex[:12]}.png"
    (d / name).write_bytes(png)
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


async def log_wear(item_ids: list[str], occasion: str | None = None, day: str | None = None) -> dict:
    ids = [i.upper() for i in item_ids]
    known = {r["id"] for r in await db.pool().fetch("SELECT id FROM items WHERE id = ANY($1::text[])", ids)}
    missing = [i for i in ids if i not in known]
    if missing:
        raise catalogue.BadRequest(f"unknown items: {', '.join(missing)}")
    worn = date.fromisoformat(day) if day else date.today()
    row = await db.pool().fetchrow(
        "INSERT INTO wear_log (worn_on, item_ids, occasion) VALUES ($1, $2, $3) RETURNING id, worn_on",
        worn, ids, occasion)
    return {"id": row["id"], "worn_on": row["worn_on"].isoformat(), "item_ids": ids}
