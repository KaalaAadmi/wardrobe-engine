from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFont, ImageOps


def open_image(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if img.mode != "RGB":
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            bg.paste(img, mask=img.split()[-1])
            return bg
        return img.convert("RGB")
    return img


def to_jpeg(data: bytes, max_side: int = 1280, quality: int = 85) -> bytes:
    """Normalise any image to an RGB JPEG no bigger than max_side; keeps model token cost down."""
    img = open_image(data)
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def crop_box(img: Image.Image, box: list[int] | None, pad: float = 0.04) -> Image.Image:
    """Crop to a 0-1000 box with a little padding."""
    if not box:
        return img
    w, h = img.size
    x1, y1, x2, y2 = box
    px, py = (x2 - x1) * pad, (y2 - y1) * pad
    left = max(0, int((x1 - px) / 1000 * w))
    top = max(0, int((y1 - py) / 1000 * h))
    right = min(w, int((x2 + px) / 1000 * w))
    bottom = min(h, int((y2 + py) / 1000 * h))
    if right - left < 10 or bottom - top < 10:
        return img
    return img.crop((left, top, right, bottom))


def _font(size: int):
    for name in ("DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def collage(tiles: list[tuple[Image.Image, str]], title: str = "", tile: int = 360, cols: int | None = None) -> bytes:
    """Lay item crops out in a grid with a caption under each. Returns PNG bytes."""
    if not tiles:
        raise ValueError("no tiles")
    cols = cols or min(len(tiles), 3)
    rows = (len(tiles) + cols - 1) // cols
    cap_h, title_h, gap = 44, (56 if title else 0), 12
    W = cols * tile + (cols + 1) * gap
    H = title_h + rows * (tile + cap_h) + (rows + 1) * gap
    canvas = Image.new("RGB", (W, H), (246, 244, 240))
    draw = ImageDraw.Draw(canvas)
    if title:
        draw.text((gap, 14), title, fill=(30, 30, 30), font=_font(28))
    f = _font(18)
    for i, (img, caption) in enumerate(tiles):
        r, c = divmod(i, cols)
        x = gap + c * (tile + gap)
        y = title_h + gap + r * (tile + cap_h + gap)
        fitted = ImageOps.contain(img, (tile, tile))
        canvas.paste((255, 255, 255), (x, y, x + tile, y + tile))
        canvas.paste(fitted, (x + (tile - fitted.width) // 2, y + (tile - fitted.height) // 2))
        text = caption if len(caption) <= 34 else caption[:33] + "…"
        draw.text((x + 4, y + tile + 10), text, fill=(40, 40, 40), font=f)
    buf = io.BytesIO()
    canvas.save(buf, "PNG")
    return buf.getvalue()
