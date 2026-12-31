"""Bilder bearbeiten mit Pillow. Gibt immer ein neues Bild zurück, das Original bleibt."""
from __future__ import annotations

import re

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from . import SkillError

Image.MAX_IMAGE_PIXELS = 120_000_000  # Schutz vor riesigen Bildern, die den Speicher füllen
COLORS = {"weiß": "#ffffff", "weiss": "#ffffff", "white": "#ffffff", "schwarz": "#000000", "black": "#000000", "rot": "#ff3b4e",
          "red": "#ff3b4e", "gelb": "#ffd84a", "yellow": "#ffd84a", "blau": "#36a2ff", "blue": "#36a2ff", "grün": "#3ad29f",
          "green": "#3ad29f", "lila": "#8a5cff", "purple": "#8a5cff", "orange": "#ff9a3c", "pink": "#ff5fa8"}
FONTS = {"win32": ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf"],
         "darwin": ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Helvetica.ttc"]}
RATIOS = {"16:9": 16 / 9, "9:16": 9 / 16, "1:1": 1.0, "4:5": 4 / 5, "4:3": 4 / 3, "3:1": 3.0}


def load(p: Path) -> Image.Image:
    try:
        im = Image.open(p)
        im.load()
    except Exception as e:
        raise SkillError(f"„{Path(p).name}“ lässt sich nicht als Bild öffnen.") from e
    im = ImageOps.exif_transpose(im)
    return im.convert("RGBA" if "A" in im.getbands() or "transparency" in im.info else "RGB")


def save(im: Image.Image, out: Path) -> Path:
    if out.suffix.lower() in (".jpg", ".jpeg", ".bmp"):
        if im.mode == "RGBA":
            bg = Image.new("RGB", im.size, "white")
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        im = im.convert("RGB")
    im.save(out, **({"quality": 93} if out.suffix.lower() in (".jpg", ".jpeg", ".webp") else {}))
    return out


def font(size: int):
    for f in FONTS.get(sys.platform, []) + ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]:
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default(size)


def color(name: str, default: str = "#ffffff") -> str:
    c = (name or "").strip().lower()
    c = COLORS.get(c, c or default)
    try:
        Image.new("RGB", (1, 1), c)
        return c
    except ValueError:
        return default


def wrap(text: str, fnt, width: int) -> str:
    lines = []
    for para in text.split("\n"):
        cur = ""
        for w in para.split():
            test = f"{cur} {w}".strip()
            if cur and fnt.getlength(test) > width:
                lines.append(cur)
                cur = w
            else:
                cur = test
        lines.append(cur)
    return "\n".join(lines)


def draw_text(im: Image.Image, text: str, position: str = "unten", size: int | str = 0, fill: str = "weiß") -> Image.Image:
    """Text mit dunklem Rand. Wird kleiner, bis er ins Bild passt."""
    im = im.convert("RGBA") if im.mode != "RGBA" else im.copy()
    w, h = im.size
    d = ImageDraw.Draw(im)
    m = re.search(r"\d+", str(size))
    k = 0.045 if re.search(r"small|klein", str(size), re.I) else 0.13 if re.search(r"big|large|gro|huge|riesig", str(size), re.I) else 0.075
    size = min(h, int(m.group())) if m and int(m.group()) else max(16, int(min(w, h * 1.6) * k))
    while True:
        fnt, stroke = font(size), max(1, size // 12)
        body = wrap(text.strip(), fnt, int(w * 0.9))
        box = d.multiline_textbbox((0, 0), body, font=fnt, stroke_width=stroke, align="center")
        tw, th = box[2] - box[0], box[3] - box[1]
        if (tw <= w * 0.95 and th <= h * 0.9) or size <= 10:
            break
        size = int(size * 0.88)
    pos = (position or "").lower()
    y = h * 0.05 if "oben" in pos or "top" in pos else (h - th) / 2 if "mitt" in pos or "cent" in pos else h * 0.95 - th
    x = w * 0.04 if "links" in pos or "left" in pos else w * 0.96 - tw if "rechts" in pos or "right" in pos else (w - tw) / 2
    d.multiline_text((x - box[0], y - box[1]), body, font=fnt, fill=color(fill), stroke_width=stroke, stroke_fill="#000000",
                     align="center")
    return im


def caption_strip(text: str, w: int, h: int) -> Image.Image:
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    return draw_text(im, text, "unten", max(16, int(min(w * 0.055, h * 0.36)))) if text.strip() else im


def text_layer(text: str, size: tuple[int, int], position: str, fill: str, px: int = 0) -> Image.Image:
    return draw_text(Image.new("RGBA", size, (0, 0, 0, 0)), text, position, px, fill)


def crop_ratio(im: Image.Image, ratio: str) -> Image.Image:
    r = RATIOS.get(ratio)
    if not r:
        raise SkillError("Mögliche Formate: " + ", ".join(RATIOS))
    w, h = im.size
    size = (int(h * r), h) if w / h > r else (w, int(w / r))
    return ImageOps.fit(im, (max(1, size[0]), max(1, size[1])), Image.Resampling.LANCZOS)


def resize(im: Image.Image, width: int = 0, height: int = 0) -> Image.Image:
    w, h = im.size
    if not width and not height:
        raise SkillError("Sag mir eine Breite oder Höhe in Pixeln.")
    width, height = int(width or w * height / h), int(height or h * width / w)
    if not (1 <= width <= 12000 and 1 <= height <= 12000):
        raise SkillError("Breite und Höhe müssen zwischen 1 und 12000 Pixeln liegen.")
    return im.resize((width, height), Image.Resampling.LANCZOS)


def adjust(im: Image.Image, brightness=1.0, contrast=1.0, saturation=1.0, sharpness=1.0, blur=0.0) -> Image.Image:
    alpha = im.getchannel("A") if im.mode == "RGBA" else None
    x = im.convert("RGB")
    for cls, v in ((ImageEnhance.Brightness, brightness), (ImageEnhance.Contrast, contrast), (ImageEnhance.Color, saturation),
                   (ImageEnhance.Sharpness, sharpness)):
        if v != 1.0:
            x = cls(x).enhance(min(5.0, max(0.0, v)))
    if blur > 0:
        x = x.filter(ImageFilter.GaussianBlur(min(100.0, blur)))
    if alpha is not None:
        x.putalpha(alpha)
    return x


def turn(im: Image.Image, how: str) -> Image.Image:
    how = str(how).lower()
    if "spiegel" in how or "flip" in how or "mirror" in how:
        return ImageOps.mirror(im)
    deg = int("".join(c for c in how if c.isdigit()) or 90)
    return im.rotate(-deg, expand=True, resample=Image.Resampling.BICUBIC)  # im Uhrzeigersinn


def place(im: Image.Image, logo: Image.Image, position: str = "unten rechts", percent: float = 18) -> Image.Image:
    im = im.convert("RGBA")
    w, h = im.size
    lw = max(1, int(w * min(100, max(1, percent)) / 100))
    logo = resize(logo.convert("RGBA"), width=lw)
    pos, m = position.lower(), int(min(w, h) * 0.03)
    x = m if "links" in pos else (w - logo.width) // 2 if "mitt" in pos and "rechts" not in pos else w - logo.width - m
    y = m if "oben" in pos else (h - logo.height) // 2 if pos.strip() == "mitte" else h - logo.height - m
    im.alpha_composite(logo, (max(0, x), max(0, y))) if logo.width <= w and logo.height <= h else im.paste(logo, (x, y), logo)
    return im


def collage(ims: list[Image.Image], columns: int = 0, cell: int = 800, gap: int = 12) -> Image.Image:
    if len(ims) < 2:
        raise SkillError("Für eine Collage brauche ich mindestens zwei Bilder.")
    ims = ims[:36]
    cols = int(columns) or (2 if len(ims) <= 4 else 3 if len(ims) <= 9 else 4)
    cols = min(max(1, cols), len(ims))
    rows = -(-len(ims) // cols)
    ch = int(cell * 9 / 16) if ims[0].width > ims[0].height else cell
    out = Image.new("RGB", (cols * cell + (cols + 1) * gap, rows * ch + (rows + 1) * gap), "#0a0b12")
    for n, im in enumerate(ims):
        t = ImageOps.fit(im.convert("RGB"), (cell, ch), Image.Resampling.LANCZOS)
        out.paste(t, (gap + n % cols * (cell + gap), gap + n // cols * (ch + gap)))
    return out
