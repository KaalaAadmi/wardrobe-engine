"""Item photos: the crop, and a transparent cut-out made locally with rembg.

A photo of a person is never cut out: the model only runs on photo types that show clothes alone
(SAFE_PHOTOS), whatever the mask would look like. The mask check below only catches bad masks.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import threading
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image

from . import db, immich
from .config import get_settings
from .imaging import crop_box, open_image

log = logging.getLogger(__name__)

SAFE_PHOTOS = {"flat_lay", "hanger", "product_shot"}  # "mixed" is the unknown fallback, so not safe
MARGIN = 0.08
MAX_SIDE = 1280
# Share of the crop a believable mask covers, by category.
AREA = {"top": (0.15, 0.92), "layer": (0.15, 0.92), "bottom": (0.12, 0.92), "shoes": (0.06, 0.92),
        "accessory": (0.01, 0.92)}
_lock = threading.Lock()


# ---------- the model ----------

@lru_cache(maxsize=1)
def _model():
    import onnxruntime as ort
    from rembg import download, new_session
    from rembg.sessions import sessions_class

    def refuse(*args, **kwargs):
        raise RuntimeError("model weights aren't on disk and nothing is downloaded at run time: "
                           "rebuild the image with CUTOUT_MODEL set")

    download.retrieve = refuse  # the Docker build downloads through rembg directly, not through here
    name = get_settings().cutout_model
    cls = next((c for c in sessions_class if c.name() == name), None)
    if cls is None or not cls.is_local():
        raise RuntimeError(f"CUTOUT_MODEL {name!r} isn't a local rembg model")
    options = ort.SessionOptions()
    options.enable_cpu_mem_arena = options.enable_mem_pattern = False  # about halves peak memory on BiRefNet
    return new_session(name, sess_opts=options)


def segment(img: Image.Image) -> Image.Image:
    """Foreground mask ("L") for one image."""
    with _lock:  # one inference at a time: the large models need gigabytes
        return _model().predict(img.convert("RGB"))[0]


def _mask_ok(mask: Image.Image, category: str) -> bool:
    m = np.asarray(mask) > 127
    low, high = AREA.get(category, (0.01, 0.92))
    edges = sum(line.mean() > 0.1 for line in (m[0], m[-1], m[:, 0], m[:, -1]))
    return bool(low <= m.mean() <= high and edges < 3)


def _cut(img: Image.Image, category: str) -> bytes | None:
    mask = segment(img).convert("L")
    if not _mask_ok(mask, category):
        return None
    out = img.convert("RGBA")
    out.putalpha(mask)
    out = out.crop(mask.point(lambda a: 255 if a > 16 else 0).getbbox())
    out.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


# ---------- the item's photo ----------

async def _identity(i: dict) -> tuple[str, str] | None:
    """(cache key, photo type) for the item's current photo, or None if it has no photo."""
    if i.get("asset_id"):
        row = await db.pool().fetchrow("SELECT checksum, photo_type FROM album_assets WHERE asset_id=$1",
                                       i["asset_id"])
        source = f"{i['asset_id']}|{row['checksum'] if row else ''}|{i.get('box')}"
        kind = row["photo_type"] if row else None
    elif i.get("product_image") and Path(i["product_image"]).exists():
        source = i["product_image"]
        kind = await db.pool().fetchval("SELECT photo_type FROM items WHERE id=$1", i["id"])
    else:
        return None
    return hashlib.sha256(source.encode()).hexdigest()[:32], kind or ""


async def _full_photo(i: dict) -> Image.Image:
    if i.get("asset_id"):
        checksum = await db.pool().fetchval("SELECT checksum FROM album_assets WHERE asset_id=$1", i["asset_id"])
        return open_image(await immich.preview(i["asset_id"], checksum or ""))
    return open_image(Path(i["product_image"]).read_bytes())


async def item_image(i: dict) -> Image.Image | None:
    """The plain crop."""
    if await _identity(i) is None:
        return None
    return crop_box(await _full_photo(i), i.get("box") if i.get("asset_id") else None)


def _file(key: str) -> Path:
    return get_settings().cache_dir / "cutouts" / f"{key}.png"


async def good(i: dict) -> Path | None:
    """The cut-out to show, only if it's still right for the item's current photo."""
    if i.get("cutout") != "ok":
        return None
    ident = await _identity(i)
    if ident is None or ident[1] not in SAFE_PHOTOS or not _file(ident[0]).exists():
        return None
    return _file(ident[0])


# ---------- making ----------

async def make(i: dict) -> None:
    """Cut out one item and record the outcome. Never raises: a failure stays 'none' and is retried."""
    try:
        ident = await _identity(i)
        if ident is None:
            return
        key, kind = ident
        status = "use_crop"
        if kind in SAFE_PHOTOS:
            path = _file(key)
            if not path.exists():
                img = crop_box(await _full_photo(i), i.get("box") if i.get("asset_id") else None, pad=MARGIN)
                png = await asyncio.to_thread(_cut, img, i.get("category", ""))
                if png:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_bytes(png)
                    tmp.replace(path)  # never leave half a PNG under the final name
            if path.exists():
                status = "ok"
        await db.pool().execute("UPDATE items SET cutout=$2 WHERE id=$1 AND NOT cutout_forced", i["id"], status)
    except Exception as e:  # noqa: BLE001 - a cut-out is never worth failing anything for
        log.warning("cut-out for %s failed: %s", i["id"], e)


async def force(item: dict, action: str) -> None:
    """PATCH {"cutout": "use_crop" | "redo"}."""
    if action == "use_crop":
        await db.pool().execute("UPDATE items SET cutout='use_crop', cutout_forced=true WHERE id=$1", item["id"])
        return
    ident = await _identity(item)
    if ident:
        _file(ident[0]).unlink(missing_ok=True)
    await db.pool().execute("UPDATE items SET cutout='none', cutout_forced=false WHERE id=$1", item["id"])
    await make({**item, "cutout": "none"})


async def jpeg_crop(i: dict) -> bytes | None:
    img = await item_image(i)
    if img is None:
        return None
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()
