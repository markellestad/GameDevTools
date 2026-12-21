"""Beats: the transcript grouped into topics & Short candidates, plus editable beats.txt.

The model only ever returns sentence IDs. Times always come from the transcript.
"""
from __future__ import annotations

import json
import re
import subprocess

from . import edl, llm
from .config import ROOT

PROMPT = """You are helping edit a recorded stream/video session for "{channel}" ({niche}). \
The creator plays and talks. Below is the transcript as numbered sentences, each with its start time and length.

Group the sentences into BEATS. A beat is a stretch where one distinct moment, match, story, or topic happens.

Rules
- A beat is a contiguous run of sentences. Beats are in order and never overlap.
- Leave out dead filler between moments (lobby waiting, menu scrolling, "okay", "let's see", BRB).
- Aim for beats between 20 seconds and 4 minutes. A 60 minute stream usually has 10 to 25.
- title: 2 to 6 punchy, honest words naming the moment/topic, usable as a YouTube chapter.
- summary: one plain sentence saying what happens.
- start_at: the first sentence in the beat that makes sense to a viewer who has seen nothing before it.
- standalone: 1 to 5. How well the beat works on its own (5 = hype/funny/complete highlight; 1 = filler chatter).
- shorts: up to 8 moments, best first, each a contiguous run of sentences inside one beat lasting \
10 to {short_max} seconds, that would pop as a vertical Short (funny reaction, clutch play, hot take, or clear highlight). \
hook: at most 8 punchy words for the Short title/hook.
- session_summary: one plain sentence describing the whole session.

Return ONLY a JSON object, no prose and no code fence:
{{"session_summary": "...",
  "beats": [{{"first": "S001", "last": "S009", "start_at": "S002", "title": "...", "summary": "...", "standalone": 4}}],
  "shorts": [{{"first": "S040", "last": "S044", "hook": "..."}}]}}
{retry}
Transcript
{transcript}
"""


def clock(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def span_len(t: float) -> str:
    t = int(round(t))
    return f"{t // 60}:{t % 60:02d}" if t >= 60 else f"{t}s"


def transcript_lines(sentences: list[dict]) -> str:
    return "\n".join(f"{s['id']} [{clock(s['start'])} {max(int(round(s['end'] - s['start'])), 1)}s] {s['text']}"
                     for s in sentences)


def extract_json(text: str) -> dict:
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        raise ValueError("no JSON object in the reply")
    try:
        return json.loads(text[a:b + 1])
    except json.JSONDecodeError:
        return json.JSONDecoder().raw_decode(text[a:])[0]


def validate(data: dict, sentences: list[dict], short_max: float) -> dict:
    index = {s["id"]: i for i, s in enumerate(sentences)}
    raw = data.get("beats")
    if not isinstance(raw, list) or not raw:
        raise ValueError("beats is missing or empty")
    beats, prev_last = [], -1
    for n, b in enumerate(raw, 1):
        first, last = b.get("first"), b.get("last")
        if first not in index or last not in index:
            raise ValueError(f"beat {n}: unknown sentence id ({first}, {last})")
        i0, i1 = index[first], index[last]
        if i1 < i0:
            raise ValueError(f"beat {n}: last ({last}) comes before first ({first})")
        if i0 <= prev_last:
            raise ValueError(f"beat {n}: starts at {first}, which overlaps the previous beat")
        prev_last = i1
        start_at = b.get("start_at")
        if start_at not in index or not i0 <= index[start_at] <= i1:
            start_at = first
        try:
            standalone = min(max(int(b.get("standalone", 3)), 1), 5)
        except (TypeError, ValueError):
            standalone = 3
        beats.append({"id": f"B{n:02d}", "first": first, "last": last, "start_at": start_at,
                      "title": str(b.get("title", f"Part {n}")).strip() or f"Part {n}",
                      "summary": str(b.get("summary", "")).strip(), "standalone": standalone,
                      "marks": ""})
    shorts = []
    for s in data.get("shorts") or []:
        first, last = s.get("first"), s.get("last")
        if first not in index or last not in index or index[last] < index[first]:
            continue
        length = sentences[index[last]]["end"] - sentences[index[first]]["start"]
        if not 5.0 <= length <= short_max * 2:
            continue
        owner = next((b["id"] for b in beats
                      if index[b["first"]] <= index[first] and index[last] <= index[b["last"]]), "")
        shorts.append({"id": f"SH{len(shorts) + 1}", "first": first, "last": last,
                       "hook": str(s.get("hook", "")).strip(), "beat": owner, "mark": "-"})
    return {"summary": str(data.get("session_summary", "")).strip(), "beats": beats,
            "shorts": shorts, "source": "llm"}


def fallback(sentences: list[dict], gap: float = 6.0, min_len: float = 20.0) -> dict:
    groups: list[list[dict]] = []
    for s in sentences:
        if groups and s["start"] - groups[-1][-1]["end"] < gap:
            groups[-1].append(s)
        else:
            groups.append([s])
    merged: list[list[dict]] = []
    for g in groups:
        if merged and g[-1]["end"] - g[0]["start"] < min_len:
            merged[-1] += g
        else:
            merged.append(g)
    beats = [{"id": f"B{n:02d}", "first": g[0]["id"], "last": g[-1]["id"], "start_at": g[0]["id"],
              "title": f"Part {n}", "summary": g[0]["text"][:90], "standalone": 3, "marks": ""}
             for n, g in enumerate(merged, 1)]
    return {"summary": "", "beats": beats, "shorts": [], "source": "fallback"}


def model_cmd(cfg: dict, model: str = "", read: bool = False) -> list[str]:
    return llm.cli_cmd(cfg, model, read)


def run_model(cfg: dict, prompt: str, model: str = "", read: bool = False,
              inputs: list | None = None, json_mode: bool = True, cache_dir=None, log=print) -> str:
    return llm.run_model(cfg, prompt, model=model, read=read, inputs=inputs,
                         json_mode=json_mode, cache_dir=cache_dir, log=log)


VISUAL_NOTE = """
You are ALSO watching and listening to the attached video. Use what actually happens on screen
(big plays, funny reactions, action bursts vs lobby/menu waiting) to score standalone higher on
exciting visual moments and pick the most scroll-stopping Shorts.
"""


def ask_model(sentences: list[dict], cfg: dict, log=print, media: list | None = None,
              cache_dir=None) -> dict:
    retry = ""
    extra = VISUAL_NOTE if media else ""
    ch = cfg.get("channel", {})
    for attempt in (1, 2):
        prompt = PROMPT.format(channel=ch.get("name", "My Channel"), niche=ch.get("niche", "gaming"),
                               short_max=cfg["shorts"]["max_seconds"],
                               transcript=transcript_lines(sentences), retry=extra + retry)
        try:
            raw = run_model(cfg, prompt, inputs=media, cache_dir=cache_dir, log=log)
            return validate(extract_json(raw), sentences, cfg["shorts"]["max_seconds"])
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            log(f"  [beats] attempt {attempt} failed: {exc}")
            retry = f"\nYour previous reply was rejected: {exc}. Fix that and return the full JSON again.\n"
    log("  [beats] using the pause-based fallback")
    return fallback(sentences)


SILENT_PROMPT = """You are reviewing a gameplay-only recording (no commentary) for "{channel}" ({niche}).
Watch the attached video and identify the best self-contained action highlights (3 to 12 moments, 12 to 60 seconds each).
Skip lobby menus and loading screens.

Return ONLY a JSON object:
{{"session_summary": "one plain sentence describing the gameplay",
  "moments": [{{"start_s": 12.0, "end_s": 34.0, "title": "2 to 6 punchy words", "summary": "what happens on screen", "score": 4, "short_hook": "short vertical hook"}}]}}
"""


def ask_model_silent(meta: dict, folder, cfg: dict, log=print) -> dict | None:
    if not llm.is_gemini(cfg):
        return None
    dur = float(meta.get("duration", 0.0))
    fps = 2 if dur <= 300 else 1
    clip = llm.make_review_clip(meta, folder, fps=fps, height=360, name=f"session_{fps}fps.mp4", log=log)
    if not clip:
        return None
    ch = cfg.get("channel", {})
    prompt = SILENT_PROMPT.format(channel=ch.get("name", "My Channel"), niche=ch.get("niche", "gaming"))
    try:
        reply = extract_json(run_model(cfg, prompt, inputs=[clip], cache_dir=folder, log=log))
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        log(f"  [beats] visual scan failed: {exc}")
        return None
    moments = []
    for n, m in enumerate(reply.get("moments") or [], 1):
        try:
            s0, s1 = float(m["start_s"]), float(m["end_s"])
        except (KeyError, TypeError, ValueError):
            continue
        s0, s1 = max(0.0, s0), min(dur, s1)
        if s1 - s0 < 5.0:
            continue
        moments.append({"id": f"M{n:02d}", "start": round(s0, 2), "end": round(s1, 2),
                        "title": str(m.get("title", f"Moment {n}")).strip() or f"Moment {n}",
                        "summary": str(m.get("summary", "")).strip(),
                        "score": min(max(int(m.get("score", 3)), 1), 5),
                        "hook": str(m.get("short_hook", "")).strip()})
    return {"summary": str(reply.get("session_summary", "")).strip(), "moments": moments, "source": "gemini-video"}


# ------------------------------------------------------------------ timing helpers

def window(sentences: list[dict], first: str, last: str) -> tuple[float, float]:
    """Source (t0, t1) around [first..last], clamped so padding never bleeds into a neighbouring word."""
    idx = {s["id"]: i for i, s in enumerate(sentences)}
    i0, i1 = idx[first], idx[last]
    s0, s1 = sentences[i0], sentences[i1]
    lead = 0.15
    if i0 > 0:
        gap_before = max(float(s0["start"]) - float(sentences[i0 - 1]["end"]), 0.0)
        lead = min(lead, gap_before * 0.5)
    tail = 0.25
    if i1 + 1 < len(sentences):
        gap_after = max(float(sentences[i1 + 1]["start"]) - float(s1["end"]), 0.0)
        tail = min(tail, gap_after * 0.5)
    return round(max(float(s0["start"]) - lead, 0.0), 3), round(float(s1["end"]) + tail, 3)


def _with_takes(segs: list, pieces: list | None, t0: float, t1: float, cfg: dict) -> list:
    inside = [p for p in pieces or [] if p["src_in"] >= t0 - 0.3 and p["src_out"] <= t1 + 0.3]
    if not inside:
        return segs
    v = cfg.get("voice", {})
    return edl.apply_takes(segs, inside, cfg["render"]["fps"], v.get("slowest", 0.5), v.get("fastest", 2.0))


def beat_segs(beat: dict, sentences: list, spans: list, cfg: dict, from_start_at: bool = False,
              pieces: list | None = None, cuts: list | None = None):
    full0, t1 = window(sentences, beat["first"], beat["last"])
    t0 = window(sentences, beat["start_at"], beat["last"])[0] if from_start_at else full0
    if any(p["src_in"] < t0 - 0.3 and p["src_out"] > full0 for p in pieces or []):
        t0 = full0
    segs = edl.tighten(spans, t0, t1, cfg["tighten"], cfg["render"]["fps"])
    if cuts:
        segs = edl.cut_out(segs, cuts, cfg["render"]["fps"])
    return _with_takes(segs, pieces, t0, t1, cfg)


def short_segs(short: dict, sentences: list, spans: list, cfg: dict, pieces: list | None = None,
               cuts: list | None = None):
    t0, t1 = window(sentences, short["first"], short["last"])
    segs = edl.tighten(spans, t0, t1, cfg["tighten"], cfg["render"]["fps"], speedup=False, keep_gap=0.5)
    if cuts:
        segs = edl.cut_out(segs, cuts, cfg["render"]["fps"])
    return _with_takes(segs, pieces, t0, t1, cfg)


def prefill(data: dict, sentences: list, spans: list, cfg: dict) -> None:
    fps = cfg["render"]["fps"]
    budget = cfg["highlights"]["target_minutes"] * 60
    used = 0.0
    for b in sorted(data["beats"], key=lambda b: -b["standalone"]):
        length = edl.total(beat_segs(b, sentences, spans, cfg), fps)
        marks = ""
        if b["standalone"] >= 3 and used + length <= budget:
            marks += "k"
            used += length
        if b["standalone"] >= 4:
            marks += "t"
        b["marks"] = marks
    kept = 0
    for s in data["shorts"]:
        length = edl.total(short_segs(s, sentences, spans, cfg), fps)
        ok = 6.0 <= length <= cfg["shorts"]["max_seconds"] + 2 and kept < cfg["shorts"]["prefill"]
        s["mark"] = "s" if ok else "-"
        kept += ok


# ------------------------------------------------------------------ review file

HEADER = """# {rid}   {length} long, {talk}% talk
# {summary}
#
# Change the FIRST word of a line to mark it. Letters can be combined (kt).
#   k  in the highlights cut        t  also its own topic video        -  neither
#   s  make this Short              -  skip it
# Move beat lines up or down to reorder the highlights cut. Edit a title in place.
# Then run:  cr cut {rid}
#
"""
LINE = re.compile(r"^\s*(\S+)\s+(B\d+|SH\d+)\s+\S+\s+\S+\s+(?:\*\d\s+)?(.*)$")


def review_text(meta: dict, data: dict, sentences: list, spans: list, cfg: dict) -> str:
    fps = cfg["render"]["fps"]
    out = [HEADER.format(rid=meta["id"], length=span_len(meta["duration"]),
                         talk=int(meta["talk_ratio"] * 100), summary=data.get("summary", ""))]
    order = data.get("order") or [b["id"] for b in data["beats"]]
    by_id = {b["id"]: b for b in data["beats"]}
    for bid in order:
        b = by_id[bid]
        t0, t1 = window(sentences, b["first"], b["last"])
        length = edl.total(beat_segs(b, sentences, spans, cfg), fps)
        out.append(f"{b['marks'] or '-':<3}{b['id']}  {clock(t0)}-{clock(t1)}  {span_len(length):>5}  "
                   f"*{b['standalone']}  {b['title']}  ::  {b['summary']}")
        for s in data["shorts"]:
            if s["beat"] == bid:
                a, z = window(sentences, s["first"], s["last"])
                length = edl.total(short_segs(s, sentences, spans, cfg), fps)
                out.append(f"     {s['mark']} {s['id']}  {clock(a)}-{clock(z)}  {span_len(length):>5}  \"{s['hook']}\"")
    return "\n".join(out) + "\n"


def apply_review(data: dict, text: str) -> dict:
    beats = {b["id"]: b for b in data["beats"]}
    shorts = {s["id"]: s for s in data["shorts"]}
    order: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = LINE.match(line)
        if not m:
            continue
        marks, ident, rest = m.group(1).lower(), m.group(2), m.group(3).strip()
        if ident in beats:
            beats[ident]["marks"] = "".join(c for c in marks if c in "kt")
            title = rest.split("::")[0].strip()
            if title:
                beats[ident]["title"] = title
            if ident not in order:
                order.append(ident)
        elif ident in shorts:
            shorts[ident]["mark"] = "s" if "s" in marks else "-"
            hook = rest.strip().strip('"').strip()
            if hook:
                shorts[ident]["hook"] = hook
    for bid, b in beats.items():
        if bid not in order:
            b["marks"] = ""
    data["order"] = order
    return data
