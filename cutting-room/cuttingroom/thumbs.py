"""Creative YouTube packaging for streamers & creators:
- AI Thumbnail Studio (hero frame picker + optional Nano Banana enhancement + beveled display text)
- 5 Vertical 9:16 Short framing modes including Streamer Facecam Split-Screen (`split_cam`)
- Tone-aware YouTube Copy Polish (`energetic` | `chill` | `factual`)
"""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from . import beats as beats_mod
from . import cardart, ff, llm, publish

THUMB_SIZE = (1280, 720)


# ------------------------------------------------------------------ hero frame & thumbnails

def _frame_score(im: Image.Image) -> float:
    arr = np.asarray(im.resize((320, 180)), dtype=np.float32)
    luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    mean_l = float(luma.mean())
    if mean_l < 12.0:
        return 0.0
    contrast = float(luma.std())
    gx = np.abs(np.diff(luma, axis=1)).mean()
    gy = np.abs(np.diff(luma, axis=0)).mean()
    sat = float((arr.max(axis=2) - arr.min(axis=2)).mean())
    return round(contrast * 1.2 + (gx + gy) * 2.0 + sat * 0.8 + min(mean_l, 90.0) * 0.2, 2)


def sample_frames(video: Path, n: int = 6, width: int = 1280) -> list[tuple[float, Image.Image]]:
    if not video.exists():
        return []
    info = ff.probe(video)
    dur = float(info.get("duration", 0.0))
    if dur <= 0.2:
        return []
    lo, hi = dur * 0.08, dur * 0.92
    times = [lo + (hi - lo) * (k / max(n - 1, 1)) for k in range(n)] if n > 1 else [dur * 0.4]
    out: list[tuple[float, Image.Image]] = []
    for t in times:
        proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video),
                               "-frames:v", "1", "-vf", f"scale={width}:-2",
                               "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True)
        if proc.returncode == 0 and proc.stdout:
            out.append((t, Image.open(io.BytesIO(proc.stdout)).convert("RGB")))
    return out


def _candidate_grid(candidates: list[tuple[float, Image.Image]], out: Path) -> Path:
    cols = min(3, len(candidates))
    rows = (len(candidates) + cols - 1) // cols
    tw, th = 426, 240
    grid = Image.new("RGB", (cols * tw, rows * th), (10, 12, 18))
    draw = ImageDraw.Draw(grid)
    for idx, (_t, im) in enumerate(candidates):
        x, y = (idx % cols) * tw, (idx // cols) * th
        grid.paste(im.resize((tw, th), Image.LANCZOS), (x, y))
        draw.rectangle((x + 6, y + 6, x + 52, y + 36), fill=(0, 0, 0))
        draw.text((x + 14, y + 12), f"#{idx + 1}", fill=(255, 225, 80))
    out.parent.mkdir(parents=True, exist_ok=True)
    grid.save(out, quality=84)
    return out


PICK_PROMPT = """You are choosing a YouTube thumbnail frame for "{channel}" ({niche}).
Video title: "{title}"
Summary: "{summary}"

Look at the numbered candidate frames (#1 to #{n}) in the attached grid.
Pick the single frame that pops best as a small YouTube thumbnail: strong action or expressive facecam,
high contrast, clear focal subject, not a loading/black screen.
Also suggest a punchy 2 to 4 word ALL-CAPS thumbnail headline, where to place the text ("bottom", "top", or "left")
so it doesn't cover the main subject or facecam, and a text color style ("brass", "steel", "neon", or "crimson").

Return ONLY JSON:
{{"pick": 1, "headline": "INSANE CLUTCH", "placement": "top", "style": "brass"}}
"""


def short_headline(title: str) -> str:
    base = title.split("|")[0].split(":")[0].strip()
    words = [w for w in base.split() if w.lower() not in ("a", "an", "the", "and", "of", "for", "in", "on", "#shorts")]
    picked = (words or base.split())[:4]
    return " ".join(picked).upper()[:26] or "HIGHLIGHTS"


def choose_frame(candidates: list[tuple[float, Image.Image]], title: str, summary: str,
                 cfg: dict, work: Path, log=print) -> dict:
    if not candidates:
        raise ValueError("no frames extracted from video")
    best_idx = max(range(len(candidates)), key=lambda i: _frame_score(candidates[i][1]))
    default_style = cfg.get("thumbnails", {}).get("style", "brass")
    fallback = {"index": best_idx, "headline": short_headline(title), "placement": "bottom", "style": default_style}
    if not llm.is_gemini(cfg) or not llm.get_api_key(cfg):
        return fallback
    grid = _candidate_grid(candidates, work / "thumb_candidates.jpg")
    ch = cfg.get("channel", {})
    prompt = PICK_PROMPT.format(channel=ch.get("name", "My Channel"), niche=ch.get("niche", "gaming"),
                                title=title, summary=summary or title, n=len(candidates))
    try:
        reply = beats_mod.extract_json(llm.run_model(cfg, prompt, inputs=[grid], cache_dir=work, log=log))
        idx = int(reply.get("pick", best_idx + 1)) - 1
        if not 0 <= idx < len(candidates):
            idx = best_idx
        headline = str(reply.get("headline", "")).strip().upper()[:26] or fallback["headline"]
        placement = str(reply.get("placement", "bottom")).lower()
        if placement not in ("bottom", "top", "left"):
            placement = "bottom"
        style = str(reply.get("style", default_style)).lower()
        if style not in cardart.STYLES:
            style = default_style
        return {"index": idx, "headline": headline, "placement": placement, "style": style}
    except Exception as exc:
        log(f"  [thumb] Gemini frame pick skipped ({exc}); using contrast score")
        return fallback


def _wrap_headline(text: str, max_chars: int = 14) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > max_chars:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return lines[:2]


def composite_thumbnail(frame: Image.Image, headline: str, cfg: dict, out: Path,
                        placement: str = "bottom", style: str = "brass") -> Path:
    base = frame.resize(THUMB_SIZE, Image.LANCZOS).convert("RGBA")
    rgb = base.convert("RGB")
    rgb = ImageEnhance.Contrast(rgb).enhance(1.16)
    rgb = ImageEnhance.Color(rgb).enhance(1.18)
    rgb = ImageEnhance.Sharpness(rgb).enhance(1.15)
    base = rgb.convert("RGBA")

    w, h = THUMB_SIZE
    grad = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    if placement == "top":
        for y in range(0, int(h * 0.42)):
            a = int(185 * (1.0 - y / (h * 0.42)) ** 1.4)
            gd.line((0, y, w, y), fill=(5, 7, 12, a))
    elif placement == "left":
        for x in range(0, int(w * 0.56)):
            a = int(190 * (1.0 - x / (w * 0.56)) ** 1.4)
            gd.line((x, 0, x, h), fill=(5, 7, 12, a))
    else:
        y0 = int(h * 0.52)
        for y in range(y0, h):
            a = int(205 * ((y - y0) / max(h - y0, 1)) ** 1.35)
            gd.line((0, y, w, y), fill=(5, 7, 12, a))
    base = Image.alpha_composite(base, grad)

    font_file = cardart.find_bold_font(cfg.get("copy", {}).get("title_font_file", ""))
    lines = _wrap_headline(headline.upper())
    rendered: list[Image.Image] = []
    if font_file:
        tmp_dir = out.parent / ".thumb_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        max_w = int(w * 0.52) if placement == "left" else (w - 110)
        for k, line in enumerate(lines):
            size = 104 if len(lines) == 1 and len(line) <= 13 else 84
            png = cardart.render(line, font_file, style if style in cardart.STYLES else "brass",
                                 tmp_dir / f"line_{k}.png", fontsize=size)
            im = Image.open(png).convert("RGBA")
            if im.width > max_w:
                scale = max_w / im.width
                im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
            rendered.append(im)
        for f in tmp_dir.glob("*.png"):
            f.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except OSError:
            pass

    if rendered:
        total_h = sum(im.height for im in rendered) + max(len(rendered) - 1, 0) * 6
        y = 36 if placement == "top" else (h - total_h) // 2 if placement == "left" else h - total_h - 40
        for im in rendered:
            x = 52 if placement == "left" else (w - im.width) // 2
            shadow = Image.new("RGBA", im.size, (0, 0, 0, 0))
            shadow.paste((5, 7, 12, 185), (0, 0), im.split()[3])
            shadow = shadow.filter(ImageFilter.GaussianBlur(8))
            base.alpha_composite(shadow, (x, y + 4))
            base.alpha_composite(im, (x, y))
            y += im.height + 6

    out.parent.mkdir(parents=True, exist_ok=True)
    base.convert("RGB").save(out, format="JPEG", quality=92, optimize=True)
    return out


ENHANCE_PROMPT = (
    "Enhance this real stream/gameplay frame for a high-CTR YouTube thumbnail ({niche}). "
    "Keep the real scene, subject, and facecam faithful—do NOT add any text. "
    "Dramatically improve lighting, color vibrancy, contrast, and focal separation so it pops on mobile."
)


def make_thumbnail(video: Path, out: Path, title: str, summary: str, cfg: dict, work: Path,
                   ai_enhance: bool = False, log=print) -> Path:
    candidates = sample_frames(video, n=6, width=1280)
    plan = choose_frame(candidates, title, summary, cfg, work, log=log)
    hero = candidates[plan["index"]][1]
    if ai_enhance and llm.is_gemini(cfg) and llm.get_api_key(cfg):
        raw_hero = work / "hero_raw.jpg"
        raw_hero.parent.mkdir(parents=True, exist_ok=True)
        hero.save(raw_hero, quality=94)
        enhanced = work / "hero_ai.jpg"
        try:
            log(f"  [thumb] enhancing hero frame with {llm.display_name(cfg['llm'].get('image_model', ''))}...")
            niche = cfg.get("channel", {}).get("niche", "gaming")
            llm.generate_image(ENHANCE_PROMPT.format(niche=niche), enhanced, cfg,
                               inputs=[raw_hero], aspect="16:9", size="2K")
            hero = Image.open(enhanced).convert("RGB")
        except Exception as exc:
            log(f"  [thumb] AI enhance skipped ({exc}); compositing real frame")
    composite_thumbnail(hero, plan["headline"], cfg, out, placement=plan["placement"], style=plan["style"])
    log(f"  [thumb] \"{plan['headline']}\" ({plan['style']}, {plan['placement']}) -> {out}")
    return out


# ------------------------------------------------------------------ vertical Shorts framing (incl. Facecam Split-Screen!)

FRAMING_PROMPT = """You are framing a 16:9 stream/gameplay video into a vertical 9:16 YouTube Short (1080x1920).
Look at these frames. Choose the best framing mode:
- "split_cam": if there is a visible webcam/facecam overlay in one corner, put the webcam on top and gameplay below.
- "fill": full 9:16 vertical crop when main action sits cleanly inside one third of the frame. Give focus_x (0.2..0.8).
- "zoom": 1.35x zoomed widescreen over blurred backdrop when mid-screen HUD/action matters.
- "letterbox": full 16:9 over blurred backdrop when wide left-to-right UI must stay visible.

Return ONLY JSON:
{{"mode": "fill", "focus_x": 0.5}}
"""


def choose_short_framing(video_or_src: Path, t0: float, t1: float, cfg: dict, work: Path, log=print) -> tuple[str, float]:
    scfg = cfg.get("shorts", {})
    configured = str(scfg.get("framing", "split_cam")).lower()
    if configured == "split_cam" and scfg.get("facecam_corner", "bottom_left") != "none":
        return "split_cam", 0.5
    if configured in ("fill", "zoom", "letterbox"):
        return configured, 0.5
    if not llm.is_gemini(cfg) or not llm.get_api_key(cfg) or not video_or_src.exists():
        return "zoom", 0.5
    times = [t0 + (t1 - t0) * f for f in (0.2, 0.5, 0.8)]
    imgs: list[tuple[float, Image.Image]] = []
    for t in times:
        proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t, 0):.2f}", "-i", str(video_or_src),
                               "-frames:v", "1", "-vf", "scale=640:-2",
                               "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True)
        if proc.returncode == 0 and proc.stdout:
            imgs.append((t, Image.open(io.BytesIO(proc.stdout)).convert("RGB")))
    if not imgs:
        return "zoom", 0.5
    grid = _candidate_grid(imgs, work / "short_framing.jpg")
    try:
        reply = beats_mod.extract_json(llm.run_model(cfg, FRAMING_PROMPT, inputs=[grid], cache_dir=work, log=log))
        mode = str(reply.get("mode", "zoom")).lower()
        if mode not in ("split_cam", "fill", "zoom", "letterbox"):
            mode = "zoom"
        if mode == "split_cam" and scfg.get("facecam_corner", "bottom_left") == "none":
            mode = "zoom"
        fx = min(max(float(reply.get("focus_x", 0.5)), 0.16), 0.84)
        return mode, round(fx, 3)
    except Exception as exc:
        log(f"  [short] smart framing fallback ({exc})")
        return "zoom", 0.5


def short_vfilter(mode: str = "zoom", focus_x: float = 0.5, captions_file: str = "captions.ass",
                  cfg: dict | None = None) -> str:
    """Build the ffmpeg video filter for a 1080x1920 vertical Short.

    Supports `split_cam` (facecam corner cropped to top ~34%, zoomed gameplay in bottom ~66%),
    `fill` (9:16 crop), `zoom` (1.35x over blurred bg), and `letterbox`.
    """
    cap = f",ass={captions_file}" if captions_file else ""
    if mode == "split_cam":
        scfg = (cfg or {}).get("shorts", {})
        corner = str(scfg.get("facecam_corner", "bottom_left")).lower()
        fw = min(max(float(scfg.get("facecam_w", 0.24)), 0.12), 0.45)
        fh = min(max(float(scfg.get("facecam_h", 0.30)), 0.12), 0.50)
        split = min(max(float(scfg.get("facecam_split", 0.34)), 0.22), 0.48)
        cam_h = int(round(1920 * split / 2)) * 2
        game_h = 1920 - cam_h
        cx = "0" if "left" in corner else f"iw-iw*{fw:.3f}"
        cy = "0" if "top" in corner else f"ih-ih*{fh:.3f}"
        gx = f"'max(0,min(iw-ih*1080/{game_h},iw*{focus_x:.3f}-ih*540/{game_h}))'"
        return (f"split=2[csrc][gsrc];"
                f"[csrc]crop=iw*{fw:.3f}:ih*{fh:.3f}:{cx}:{cy},"
                f"scale=1080:{cam_h}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:{cam_h}[cam];"
                f"[gsrc]crop=ih*1080/{game_h}:ih:{gx}:0,scale=1080:{game_h}:flags=lanczos[game];"
                f"[cam][game]vstack=inputs=2{cap}")
    if mode == "fill":
        x_expr = f"'max(0,min(iw-ih*9/16,iw*{focus_x:.3f}-ih*9/32))'"
        return f"crop=ih*9/16:ih:{x_expr}:0,scale=1080:1920:flags=lanczos{cap}"
    if mode == "zoom":
        x_expr = f"'max(0,min(iw-iw/1.35,iw*{focus_x:.3f}-iw/2.7))'"
        return (f"split=2[bg][fg];"
                f"[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=28,eq=brightness=-0.12[b];"
                f"[fg]crop=iw/1.35:ih:{x_expr}:0,scale=1080:-2:flags=lanczos[f];"
                f"[b][f]overlay=(W-w)/2:(H-h)/2-90{cap}")
    return (f"split=2[bg][fg];"
            f"[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=24[b];"
            f"[fg]scale=1080:-2[f];"
            f"[b][f]overlay=(W-w)/2:(H-h)/2{cap}")


# ------------------------------------------------------------------ YouTube copy polish

TONE_GUIDES = {
    "energetic": "Punchy, fun, curiosity-driven streamer YouTube tone (like top Twitch-to-YouTube highlight channels). Still truthful to what actually happens in the clip.",
    "chill": "Relaxed, conversational, authentic creator tone. Clear and inviting without shouty clickbait.",
    "factual": "Plain, direct, no-hype informative tone focused on exactly what is shown.",
}

COPY_PROMPT = """You are writing YouTube metadata for creator "{channel}" ({niche}).
Tone: {tone_guide}

Current draft title: "{title}"
Video kind: {kind}
Current draft description:
{description}

Transcript from this video:
{transcript}

Rules:
- Title: <= 70 characters (or <= 55 chars with #shorts for Shorts). Make viewers want to click while staying honest to the transcript.
- Description: 2-3 tight sentences describing the highlight, grounded in the transcript. Preserve any Chapters and social links from the current description verbatim.
- Tags: 10 to 14 relevant YouTube search tags.

Return ONLY JSON:
{{"title": "...", "description": "...", "tags": ["gaming", "twitch", "..."]}}
"""


def polish_copy(item_folder: Path, kind: str, transcript: str, cfg: dict, log=print) -> dict:
    fields = publish.post_fields(item_folder)
    if not fields["title"] and not fields["description"]:
        raise ValueError(f"no post.md in {item_folder}")
    ch = cfg.get("channel", {})
    tone = str(ch.get("tone", "energetic")).lower()
    prompt = COPY_PROMPT.format(
        channel=ch.get("name", "My Channel"),
        niche=ch.get("niche", "gaming & streams"),
        tone_guide=TONE_GUIDES.get(tone, TONE_GUIDES["energetic"]),
        title=fields["title"],
        kind=kind,
        description=fields["description"],
        transcript=transcript[:6000] or "(gameplay / reaction clip)",
    )
    model = cfg["llm"].get("deep_model") or ""
    reply = beats_mod.extract_json(llm.run_model(cfg, prompt, model=model, log=log))
    title = str(reply.get("title", "")).strip()[:100] or fields["title"]
    desc = str(reply.get("description", "")).strip() or fields["description"]
    tags = [str(t).strip() for t in (reply.get("tags") or []) if str(t).strip()][:15]
    publish.update_post(item_folder, title=title, description=desc, tags=tags,
                        note=f"Copy polished by {llm.display_name(llm.active_model(cfg, model))}.")
    log(f"  [copy] {title} ({len(tags)} tags)")
    return {"title": title, "description": desc, "tags": tags}
