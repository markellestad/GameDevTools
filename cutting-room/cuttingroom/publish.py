"""Text that ships beside a video (SRT, gold word-highlight karaoke ASS, post.md), outbox queue, and shelf."""
from __future__ import annotations

import html
import json
import re
import shutil
from datetime import datetime
from pathlib import Path

from .beats import span_len
from .config import ROOT

# ------------------------------------------------------------------ subtitles

def srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def write_srt(cues: list, path: Path) -> None:
    path.write_text("\n".join(f"{i}\n{srt_time(a)} --> {srt_time(b)}\n{text}\n"
                              for i, (a, b, text) in enumerate(cues, 1)), encoding="utf-8")


def ass_time(t: float) -> str:
    cs = int(round(max(t, 0) * 100))
    return f"{cs // 360000}:{cs % 360000 // 6000:02d}:{cs % 6000 // 100:02d}.{cs % 100:02d}"


def _ass_text(text: str) -> str:
    return text.replace("{", "(").replace("}", ")").replace("\n", " ")


ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def title_ass(title: str, font: str, path: Path, start: float = 0.4, end: float = 4.6) -> None:
    style = f"Style: T,{font or 'Arial'},54,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,4,2,7,70,70,60,1"
    body = ASS_HEAD.format(w=1920, h=1080, style=style)
    body += f"Dialogue: 0,{ass_time(start)},{ass_time(end)},T,,0,0,0,,{{\\fad(300,500)}}{_ass_text(title)}\n"
    path.write_text(body, encoding="utf-8")


def captions_ass(cues: list, path: Path, margin_v: int = 1310) -> None:
    style = f"Style: C,Arial,70,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,5,2,8,70,70,{margin_v},1"
    body = ASS_HEAD.format(w=1080, h=1920, style=style)
    body += "".join(f"Dialogue: 0,{ass_time(a)},{ass_time(b)},C,,0,0,0,,{_ass_text(text)}\n"
                    for a, b, text in cues)
    path.write_text(body, encoding="utf-8")


def captions_ass_karaoke(word_groups: list[list[tuple[float, float, str]]], path: Path,
                         highlight: str = "&H003CE2F6", margin_v: int = 1320) -> None:
    """Word-highlight captions for 1080x1920 Shorts: active spoken word pops in gold."""
    style = f"Style: C,Arial,76,&H00FFFFFF,&H00FFFFFF,&H0005070C,&HA0000000,-1,0,0,0,100,100,0,0,1,6,2,8,64,64,{margin_v},1"
    lines = [ASS_HEAD.format(w=1080, h=1920, style=style)]
    for grp in word_groups:
        if not grp:
            continue
        for idx, (wa, wb, _word) in enumerate(grp):
            end = grp[idx + 1][0] if idx + 1 < len(grp) else wb
            end = max(end, wa + 0.06)
            parts = []
            for j, (_a, _b, txt) in enumerate(grp):
                clean = _ass_text(txt)
                if j == idx:
                    parts.append(f"{{\\c{highlight}\\fscx108\\fscy108}}{clean}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}")
                else:
                    parts.append(clean)
            lines.append(f"Dialogue: 0,{ass_time(wa)},{ass_time(end)},C,,0,0,0,,{' '.join(parts)}\n")
    path.write_text("".join(lines), encoding="utf-8")


def word_groups_for_shorts(words: list[dict], segs: list, fps: float, *,
                           take_words: dict | None = None, skip: set | None = None,
                           max_words: int = 3, max_chars: int = 20,
                           max_dur: float = 2.0) -> list[list[tuple[float, float, str]]]:
    from . import edl
    starts = edl.out_starts(segs, fps)
    placed: list[tuple[float, float, str]] = []
    used: set[int] = set(skip or ())
    edge = 0.1
    for i, seg in enumerate(segs):
        if seg.take:
            end = seg.take_in + seg.out_dur(fps)
            for w in (take_words or {}).get(seg.take, []):
                mid = (w["start"] + w["end"]) / 2
                if seg.take_in <= mid < end:
                    a = starts[i] + max(w["start"], seg.take_in) - seg.take_in
                    b = starts[i] + min(w["end"], end) - seg.take_in
                    placed.append((a, max(b, a + 0.06), w["word"]))
            continue
        if not seg.voice or seg.speed != 1.0:
            continue
        for n, w in enumerate(words):
            mid = (w["start"] + w["end"]) / 2
            if n not in used and seg.src_in - edge <= mid < seg.src_out + edge:
                used.add(n)
                a = starts[i] + min(max(w["start"], seg.src_in), seg.src_out - 0.05) - seg.src_in
                b = starts[i] + min(max(w["end"], seg.src_in), seg.src_out) - seg.src_in
                placed.append((a, max(b, a + 0.06), w["word"]))
    groups: list[list[tuple[float, float, str]]] = []
    cur: list[tuple[float, float, str]] = []
    for a, b, text in placed:
        if cur:
            length = sum(len(w[2]) + 1 for w in cur) + len(text)
            if (length > max_chars or a - cur[-1][1] > 0.65 or b - cur[0][0] > max_dur
                    or cur[-1][2][-1:] in ".?!" or len(cur) >= max_words):
                groups.append(cur)
                cur = []
        cur.append((a, b, text))
    if cur:
        groups.append(cur)
    return groups


# ------------------------------------------------------------------ post.md

def safe_name(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*]', "", text)).strip()[:90]


def yt_clock(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def write_post(folder: Path, cfg: dict, *, kind: str, title: str, summary: str, video: Path,
               facts: dict, chapters: list, source: str, notes: list[str]) -> None:
    links = [ln.strip() for ln in cfg.get("channel", {}).get("links", []) if str(ln).strip()]
    lines = [f"# {title}", "",
             f"- Kind: {kind} | Length: {span_len(facts['seconds'])} | {facts['size']} at {facts['fps']:g} fps"
             f" | Loudness: {facts['lufs']} LUFS",
             f"- From: {source} | Made: {datetime.now():%Y-%m-%d %H:%M}",
             f"- File: {video.name}"]
    lines += [f"- Note: {n}" for n in notes]
    lines += ["", "Draft metadata — click Polish copy or edit in Cutting Room before staging.", "",
              "## Title", "", title, "", "## Description", "", summary or "(add a short description)", ""]
    if chapters:
        lines += ["Chapters:"] + [f"{yt_clock(t)} {name}" for t, name in chapters] + [""]
    if links:
        lines += links
    if (folder / "captions.srt").exists():
        lines += ["", "## Captions", "", "captions.srt is uploaded automatically when staging on YouTube."]
    (folder / "post.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def update_post(folder: Path, *, title: str | None = None, description: str | None = None,
                tags: list[str] | None = None, note: str | None = None) -> Path:
    post = folder / "post.md"
    if not post.exists():
        raise ValueError(f"no post.md in {folder}")
    text = post.read_text(encoding="utf-8")
    if note:
        text = re.sub(r"Draft metadata[^\n]*", note, text)

    def replace_sec(src: str, name: str, val: str) -> str:
        pat = rf"(^## {name}\n)(.*?)(?=^## |\Z)"
        if re.search(pat, src, flags=re.S | re.M):
            return re.sub(pat, lambda m: f"{m.group(1)}\n{val.strip()}\n\n", src, count=1, flags=re.S | re.M)
        return src.rstrip() + f"\n\n## {name}\n\n{val.strip()}\n"

    if title is not None:
        text = replace_sec(text, "Title", title)
        text = re.sub(r"^# .+$", f"# {title.strip()}", text, count=1, flags=re.M)
    if description is not None:
        text = replace_sec(text, "Description", description)
    if tags is not None:
        clean = ", ".join(t.strip() for t in tags if t.strip())
        if clean:
            text = replace_sec(text, "Tags", clean)
    post.write_text(text.rstrip() + "\n", encoding="utf-8")
    return post


def post_fields(folder: Path) -> dict:
    post = folder / "post.md"
    if not post.exists():
        return {"title": "", "description": "", "tags": []}
    text = post.read_text(encoding="utf-8")

    def section(name: str) -> str:
        m = re.search(rf"^## {name}\n(.*?)(?=^## |\Z)", text, flags=re.S | re.M)
        return m.group(1).strip() if m else ""
    return {"title": section("Title"), "description": section("Description"),
            "tags": [t.strip() for t in section("Tags").replace("\n", ",").split(",") if t.strip()]}


# ------------------------------------------------------------------ outbox queue

def queue_path(cfg: dict) -> Path:
    return cfg["paths"]["outbox"] / "queue.json"


def load_queue(cfg: dict) -> dict:
    p = queue_path(cfg)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_queue(cfg: dict, queue: dict) -> None:
    cfg["paths"]["outbox"].mkdir(parents=True, exist_ok=True)
    queue_path(cfg).write_text(json.dumps(queue, indent=1), encoding="utf-8")


def register(cfg: dict, key: str, *, kind: str, rec: str, title: str, folder: Path, video: Path,
             seconds: float) -> None:
    queue = load_queue(cfg)
    old = queue.get(key, {})
    queue[key] = {"kind": kind, "rec": rec, "title": title, "folder": str(folder), "video": video.name,
                  "seconds": round(seconds, 1), "status": old.get("status", "ready"),
                  "made": datetime.now().isoformat(timespec="seconds"), "posted": old.get("posted")}
    if old.get("youtube"):
        queue[key]["youtube"] = old["youtube"]
    save_queue(cfg, queue)


def find_items(queue: dict, needle: str) -> list[str]:
    return [k for k, v in queue.items() if needle.lower() in k.lower() or needle.lower() in v["title"].lower()]


def set_posted(item: dict, posted: bool) -> None:
    up = item.get("youtube")
    item["status"] = "posted" if posted else "staged" if up and not up.get("gone") else "ready"
    item["posted"] = datetime.now().isoformat(timespec="seconds") if posted else None


def set_skipped(item: dict, skipped: bool) -> None:
    if skipped and item["status"] == "posted":
        raise ValueError(f"'{item['title']}' is already marked as posted")
    if skipped:
        item["status"] = "skipped"
    elif item["status"] == "skipped":
        set_posted(item, False)


def _mark(cfg: dict, needle: str, change) -> list[str]:
    queue = load_queue(cfg)
    hits = find_items(queue, needle)
    if len(hits) == 1:
        change(queue[hits[0]])
        save_queue(cfg, queue)
    return hits


def mark_posted(cfg: dict, needle: str, posted: bool = True) -> list[str]:
    return _mark(cfg, needle, lambda item: set_posted(item, posted))


def mark_skipped(cfg: dict, needle: str, skipped: bool = True) -> list[str]:
    return _mark(cfg, needle, lambda item: set_skipped(item, skipped))


def discard(cfg: dict, key: str) -> None:
    item = load_queue(cfg).get(key)
    if not item or item["status"] != "skipped":
        raise ValueError("only an item that has been set aside can be deleted")
    folder = Path(item["folder"]).resolve()
    if cfg["paths"]["outbox"].resolve() not in folder.parents:
        raise ValueError("not a folder in the outbox")
    if folder.exists():
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            raise ValueError(f"could not delete it: {exc}") from exc


# ------------------------------------------------------------------ shelf

def library(cfg: dict) -> list[dict]:
    metas = []
    lib = cfg["paths"]["library"]
    if not lib.exists():
        return []
    for meta_file in lib.glob("*/meta.json"):
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        beats_file = meta_file.parent / "beats.json"
        meta["n_beats"] = len(json.loads(beats_file.read_text(encoding="utf-8"))["beats"]) if beats_file.exists() else 0
        metas.append(meta)
    return sorted(metas, key=lambda m: m["start"], reverse=True)


def talk_label(meta: dict) -> str:
    if meta.get("is_clip"):
        return "clip"
    if meta["narrated"]:
        return f"{int(meta['talk_ratio'] * 100)}%"
    return "brief" if meta["n_words"] else "silent"


def status_text(cfg: dict) -> str:
    queue = load_queue(cfg)
    out = [f"{'recording':<34}{'length':>8}{'kind':>8}{'beats':>7}  outbox", "-" * 78]
    for m in library(cfg):
        items = [v for v in queue.values() if v["rec"] == m["id"]]
        ready = sum(v["status"] == "ready" for v in items)
        staged = sum(v["status"] == "staged" for v in items)
        posted = sum(v["status"] == "posted" for v in items)
        box = (f"{ready} ready, " + (f"{staged} staged, " if staged else "") + f"{posted} posted") if items else ""
        out.append(f"{m['id'][:33]:<34}{span_len(m['duration']):>8}{talk_label(m):>8}{m['n_beats'] or '':>7}  {box}")
    ready = [v for v in queue.values() if v["status"] == "ready"]
    if ready:
        out += ["", "Ready to stage/post:"] + [f"  [{v['kind']}] {v['title']}  ({span_len(v['seconds'])})"
                                               for v in sorted(ready, key=lambda v: v["made"])]
    return "\n".join(out)


def write_shelf(cfg: dict) -> Path:
    queue = load_queue(cfg)
    rows = []
    for m in library(cfg):
        folder = cfg["paths"]["library"] / m["id"]
        items = [v for v in queue.values() if v["rec"] == m["id"]]
        tags = "".join(f'<span class="tag {v["status"]}">{html.escape(v["kind"])}: '
                       f'{html.escape(v["title"].split(" | ")[0][:60])}</span>' for v in items)
        rows.append(f'<tr><td>{html.escape(m["id"])}</td><td>{span_len(m["duration"])}</td>'
                    f'<td>{talk_label(m)}</td><td>{tags}</td></tr>')
    out = ROOT / "shelf.html"
    out.write_text(
        f"<!doctype html><meta charset=utf-8><title>Cutting Room Shelf</title>"
        f"<body style='font:14px sans-serif;background:#111;color:#eee;padding:24px'>"
        f"<h1>Cutting Room Shelf</h1><table>{''.join(rows)}</table></body>",
        encoding="utf-8",
    )
    return out
