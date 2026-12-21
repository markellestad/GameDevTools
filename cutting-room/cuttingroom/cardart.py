"""Bold beveled headline art for YouTube thumbnails and title cards.

Automatically resolves a bold system font (Impact, Arial Black, Segoe UI Black, DejaVu Sans Bold)
when no custom TTF/OTF is configured in Settings.
"""
from __future__ import annotations

import os
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

STYLES = {
    "brass": ("#e8b949", "#fff0b3", "#8a5f14"),
    "steel": ("#e6ecf5", "#ffffff", "#7d8aa0"),
    "neon": ("#3ecfb2", "#c8fff4", "#0e5c4e"),
    "crimson": ("#f2545b", "#ffc4c7", "#8a1c22"),
}
HALO = "#05070c"
HALO_U, BEVEL_U = 12, 4
SS = 4


def find_bold_font(preferred: str = "") -> str:
    """Return a valid bold display font path on Windows, macOS, or Linux."""
    if preferred and Path(preferred).is_file():
        return preferred
    candidates = [
        # Windows
        r"C:\Windows\Fonts\impact.ttf",
        r"C:\Windows\Fonts\ariblk.ttf",
        r"C:\Windows\Fonts\seguibl.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        # macOS
        "/System/Library/Fonts/Supplemental/Impact.ttf",
        "/System/Library/Fonts/Supplemental/Arial Black.ttf",
        "/Library/Fonts/Arial Bold.ttf",
        # Linux
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    user_fonts = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts"
    if user_fonts.is_dir():
        for p in sorted(user_fonts.glob("*.otf")) + sorted(user_fonts.glob("*.ttf")):
            if any(k in p.stem.lower() for k in ("black", "bold", "heavy", "impact")):
                candidates.insert(0, str(p))
    for path in candidates:
        if Path(path).is_file():
            return path
    return ""


def _grow(mask: Image.Image, r: int) -> Image.Image:
    return mask.filter(ImageFilter.MaxFilter(2 * r + 1)) if r > 0 else mask


def _shrink(mask: Image.Image, r: int) -> Image.Image:
    return mask.filter(ImageFilter.MinFilter(2 * r + 1)) if r > 0 else mask


def render(text: str, font_file: str, style: str, out: Path, fontsize: int = 120) -> Path:
    """Render a transparent PNG of beveled display text with a crisp dark halo."""
    face_c, lit_c, shade_c = STYLES.get(style, STYLES["brass"])
    resolved = find_bold_font(font_file)
    font = ImageFont.truetype(resolved, fontsize * SS) if resolved else ImageFont.load_default()
    l, t, r, b = font.getbbox(text)
    cap = max(b - t, 20)
    halo, bevel = max(1, round(cap * HALO_U / 100)), max(1, round(cap * BEVEL_U / 100))
    pad = halo + bevel + 4
    size = (max(r - l + 2 * pad, 8), max(b - t + 2 * pad, 8))
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).text((pad - l, pad - t), text, font=font, fill=255)
    mask = mask.point(lambda v: 255 if v >= 128 else 0)
    ring = ImageChops.subtract(mask, _shrink(mask, bevel))
    from_up_left = ImageChops.offset(mask, bevel, bevel)
    lit = ImageChops.subtract(ring, from_up_left)
    shade = ImageChops.subtract(ring, lit)
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    img.paste(Image.new("RGBA", size, HALO), (0, 0), _grow(mask, halo).filter(ImageFilter.GaussianBlur(SS / 2)))
    for colour, m in ((face_c, mask), (lit_c, lit), (shade_c, shade)):
        img.paste(Image.new("RGBA", size, colour), (0, 0), m.filter(ImageFilter.GaussianBlur(SS / 4)))
    img = img.resize((max(size[0] // SS, 1), max(size[1] // SS, 1)), Image.LANCZOS)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out
