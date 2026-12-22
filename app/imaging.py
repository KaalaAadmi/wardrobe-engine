from __future__ import annotations

import io

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont, ImageOps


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
    return ImageFont.load_default(size)


# ---------- flat-lay ----------

CANVAS = (1080, 1350)
ORDER = ("layer", "bottom", "top", "shoes", "accessory")  # drawing order: later pieces lie on top


def layout(slots: list[str]) -> list[tuple[int, int, int, int]]:
    """The box each piece is fitted into, in the order given. The boxes set the size per slot."""
    dx = -60 if "accessory" in slots else 0  # make room for the accessory column
    layers, accessories = slots.count("layer"), slots.count("accessory")
    seen = {"layer": 0, "accessory": 0}
    boxes = []
    for slot in slots:
        n = seen.get(slot, 0)
        if slot == "layer":  # beside and behind the top; further ones peek out below-left
            box = (80 + 40 * n + dx, 50 + 70 * n, 520 + 40 * n + dx, 630 + 70 * n)
        elif slot == "top":
            box = (430 + dx, 70, 930 + dx, 600) if layers else (290 + dx, 60, 790 + dx, 590)
        elif slot == "bottom":
            box = (310 + dx, 550, 770 + dx, 1125)
        elif slot == "shoes":
            box = (340 + dx, 1145, 740 + dx, 1320)
        else:
            h = min(260, 1000 // accessories)
            box = (850, 170 + n * h, 1045, 150 + (n + 1) * h)
        seen[slot] = n + 1
        boxes.append(box)
    return boxes


def _framed(img: Image.Image) -> Image.Image:
    """A crop on a white card with rounded corners, for items without a cut-out."""
    card = Image.new("RGBA", (img.width + 24, img.height + 24), (255, 255, 255, 255))
    card.paste(img.convert("RGB"), (12, 12))
    mask = Image.new("L", card.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, card.width - 1, card.height - 1], radius=28, fill=255)
    card.putalpha(mask)
    return card


def flatlay(pieces: list[tuple[str, Image.Image, bool]], background: str, label: str = "") -> bytes:
    """One portrait flat-lay from (slot, image, is_cutout) pieces. Returns PNG bytes."""
    if not pieces:
        raise ValueError("no pieces")
    canvas = Image.new("RGBA", CANVAS, ImageColor.getrgb(background))
    placed = list(zip(pieces, layout([p[0] for p in pieces]), strict=True))
    for (_, img, is_cutout), (x1, y1, x2, y2) in sorted(placed, key=lambda p: ORDER.index(p[0][0])):
        frame = 0 if is_cutout else 24
        fitted = ImageOps.contain(img, (x2 - x1 - frame, y2 - y1 - frame))  # keeps the aspect ratio
        fitted = fitted.convert("RGBA") if is_cutout else _framed(fitted)
        x, y = x1 + (x2 - x1 - fitted.width) // 2, y1 + (y2 - y1 - fitted.height) // 2
        pad = 40
        alpha = Image.new("L", (fitted.width + 2 * pad, fitted.height + 2 * pad), 0)
        alpha.paste(fitted.getchannel("A").point(lambda a: a * 28 // 100), (pad, pad))
        shadow = Image.new("RGBA", alpha.size, (40, 30, 20, 0))
        shadow.putalpha(alpha.filter(ImageFilter.GaussianBlur(14)))
        for layer, at in ((shadow, (x - pad + 8, y - pad + 14)), (fitted, (x, y))):
            sheet = Image.new("RGBA", CANVAS, (0, 0, 0, 0))
            sheet.paste(layer, at)  # paste clips at the edges, alpha_composite alone doesn't
            canvas.alpha_composite(sheet)
    if label:
        draw, font = ImageDraw.Draw(canvas), _font(28)
        if draw.textlength(label, font=font) > 240:
            while label and draw.textlength(label + "…", font=font) > 240:
                label = label[:-1]
            label += "…"
        dark = sum(ImageColor.getrgb(background)[:3]) < 384
        draw.text((32, CANVAS[1] - 48), label, fill=(235, 232, 226) if dark else (70, 62, 54), font=font)
    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, "PNG")
    return buf.getvalue()
