"""Stand-ins for cutout._cut that run inside the real child process, so they must be importable."""
from __future__ import annotations

import os
import time

from PIL import Image, ImageChops

from app import cutout

REAL_CUT = cutout._cut


def _fake_mask(img: Image.Image) -> Image.Image:
    rgb = img.convert("RGB")
    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))).convert("L")
    return diff.point(lambda v: 255 if v > 30 else 0)


def works(img: Image.Image, category: str) -> bytes | None:
    cutout.segment = _fake_mask  # the model only; the mask check and PNG code are the real ones
    return REAL_CUT(img, category)


def dies(img: Image.Image, category: str) -> bytes | None:
    os._exit(1)


def hogs(img: Image.Image, category: str) -> bytes | None:
    held = []
    for _ in range(40):  # 800 MB; returns a cut-out if nothing stops it
        held.append(bytearray(b"x") * (20 * 1024 * 1024))
        time.sleep(0.05)
    return works(img, category)
