"""Contact sheets: what was on screen while each sentence of a beat was said.

One image per beat, a grid of frames taken from the middle of its sentences, each labelled with
the sentence id and the time, so the feedback model can tie a remark about the picture to the
words. Frames come from the small preview copy when there is one (quick to seek), else from the
recording itself. Sheets are cached under library/<recording>/frames/ by beat and sentence range.
"""
from __future__ import annotations

import io
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

TILE_W = 480


def pick(sents: list[dict], n: int) -> list[dict]:
    """At most n sentences, spread evenly, always including the first and the last."""
    if len(sents) <= n:
        return sents
    if n <= 1:
        return sents[:1]
    step = (len(sents) - 1) / (n - 1)
    return [sents[round(k * step)] for k in range(n)]


def grab(src: Path, t: float, width: int = TILE_W) -> Image.Image | None:
    proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t, 0):.2f}", "-i", str(src), "-frames:v", "1",
                           "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "png", "-"],
                          capture_output=True)
    if proc.returncode != 0 or not proc.stdout:
        return None
    return Image.open(io.BytesIO(proc.stdout)).convert("RGB")


def _font(size: int):
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def sheet(folder: Path, meta: dict, beat: dict, sents: list[dict], n: int = 12, cols: int = 3) -> Path | None:
    """The beat's contact sheet (made once, then reused). None if no frame could be read."""
    chosen = pick(sents, n)
    out = folder / "frames" / f"{beat['id']}-{beat['first']}-{beat['last']}-{len(chosen)}.jpg"
    if out.exists():
        return out
    proxy = folder / "proxy.mp4"
    src = proxy if proxy.exists() else Path(meta["source"])
    if not src.exists():
        return None
    times = [(s["start"] + s["end"]) / 2 for s in chosen]
    with ThreadPoolExecutor(max_workers=4) as pool:
        imgs = list(pool.map(lambda t: grab(src, t), times))
    tiles = [(s, im) for s, im in zip(chosen, imgs) if im is not None]
    if not tiles:
        return None
    w, h = TILE_W, max(im.height for _, im in tiles)
    rows = (len(tiles) + cols - 1) // cols
    canvas = Image.new("RGB", (cols * w + (cols - 1) * 4, rows * h + (rows - 1) * 4), (20, 20, 20))
    font = _font(22)
    for k, (s, im) in enumerate(tiles):
        x, y = (k % cols) * (w + 4), (k // cols) * (h + 4)
        canvas.paste(im, (x, y))
        label = f"{s['id']}  {int(s['start']) // 60}:{int(s['start']) % 60:02d}"
        d = ImageDraw.Draw(canvas)
        box = d.textbbox((x + 8, y + 6), label, font=font)
        d.rectangle((box[0] - 5, box[1] - 4, box[2] + 5, box[3] + 4), fill=(0, 0, 0))
        d.text((x + 8, y + 6), label, fill=(255, 230, 80), font=font)
    out.parent.mkdir(exist_ok=True)
    canvas.save(out, quality=82)
    return out
