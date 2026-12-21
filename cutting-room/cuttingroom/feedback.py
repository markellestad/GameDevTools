"""Commentary & pacing feedback: where trimming or re-recording pays off most."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import beats as beats_mod
from . import coach, edl, frames, llm
from .config import ROOT

FILLERS = ["um", "uh", "er", "you know", "i mean", "kind of", "sort of", "basically", "actually",
           "literally", "essentially", "obviously", "i guess", "so yeah", "okay so", "let's see", "anyway", "anyways"]
AREAS = ("opening", "focus", "clarity", "pacing", "delivery", "ending", "picture", "audio")
FIXES = ("resay", "cut", "keep")
REWORK = ("none", "part", "all")

PROMPT = """You are an editing & commentary coach for a streamer/creator ("{channel}", {niche}). They \
record live streams or sessions and cut them into YouTube highlights, topic videos, and Shorts. They can \
one-click trim weak sentences out or re-record a line. Tell them where tightening pays off most.

Judge each beat as a standalone YouTube clip against these practices:
- Opening: hooks the viewer immediately; no warm-up ("okay", "so", "let's see") or dead lobby chatter.
- Focus: makes one clear moment or point; side tracks are trimmed.
- Clarity: easy to follow for someone who wasn't in live chat.
- Pacing: no long dead stretches where nothing happens.
- Delivery: restarts, filler phrases, and energy drops weaken an otherwise great clip.
- Ending: lands cleanly on the payoff instead of trailing off.
{pictures}
Rules
- Use the measured stats (pace, lead-in, longest silence, fillers). Do not estimate times yourself.
- tips: at most {max_tips} per beat, most valuable first. A clip that already works gets none.
- Each tip names the sentence ids it applies to (inside that beat) and uses area in {areas}, \
fix in ("resay", "cut", "keep"), rework in ("none", "part", "all"), and payoff 1..3 (give 3 to at most a quarter of beats).
- habits: up to 5 recurring session patterns, addressed as "you".
- Do not flatter or pad.
{deep}{memory}
Return ONLY a JSON object, no prose and no code fence:
{{"habits": [{{"area": "delivery", "text": "..."}}],
  "beats": [{{"id": "B01", "verdict": "...", "rework": "part", "payoff": 2,{extra}
             "tips": [{{"area": "opening", "fix": "cut", "sentences": ["S001", "S002"], "tip": "..."}}]}}]}}
{retry}
Beats
{beats}
"""


def _norm(text: str) -> str:
    return " " + re.sub(r"[^a-z' ]+", " ", text.lower().replace("’", "'")) + " "


def fillers(text: str) -> Counter:
    flat = re.sub(r"\s+", " ", _norm(text))
    return Counter({f: n for f in FILLERS if (n := len(re.findall(rf"(?<= ){re.escape(f)}(?= )", flat)))})


def restarts(text: str) -> int:
    toks = _norm(text).split()
    return sum(a == b for a, b in zip(toks, toks[1:]))


def measure(beat: dict, sentences: list[dict], spans: list, cfg: dict) -> dict:
    f = cfg["feedback"]
    index = {s["id"]: i for i, s in enumerate(sentences)}
    sents = sentences[index[beat["first"]]: index[beat["last"]] + 1]
    t0, t1 = sents[0]["start"], sents[-1]["end"]
    talk = edl.clip_spans(spans, t0 - 0.3, t1 + 0.3)
    spoken = sum(e - s for s, e in talk)
    gaps = [b[0] - a[1] for a, b in zip(talk, talk[1:])]
    n_words = sum(len(s["text"].split()) for s in sents)
    text = " ".join(s["text"] for s in sents)
    fill = fillers(text)
    wpm = round(n_words / spoken * 60) if spoken >= 5 else 0
    lead_in = sentences[index[beat["start_at"]]]["start"] - t0
    longest = max(gaps, default=0.0)
    again = restarts(text)
    minutes = max(spoken / 60, 0.25)
    m = {"words": n_words, "spoken": round(spoken, 1), "wpm": wpm, "lead_in": round(lead_in, 1),
         "longest_silence": round(longest, 1), "silences": sum(g >= cfg["tighten"]["speedup_gap"] for g in gaps),
         "fillers": dict(fill.most_common(4)), "restarts": again,
         "long_sentences": [s["id"] for s in sents if len(s["text"].split()) > f["long_sentence_words"]], "notes": []}
    n = m["notes"]
    if wpm > f["fast_wpm"]:
        n.append(f"Fast: {wpm} wpm.")
    elif 0 < wpm < f["slow_wpm"]:
        n.append(f"Slow: {wpm} wpm.")
    if lead_in >= f["lead_in"]:
        n.append(f"{lead_in:.0f} s of warm-up before the first standalone sentence.")
    if longest >= f["silence"]:
        n.append(f"Longest silence {m['longest_silence']:.0f} s.")
    if sum(fill.values()) >= 3 and sum(fill.values()) / minutes >= f["fillers_per_minute"]:
        n.append("Filler: " + ", ".join(f"\"{k}\" x{v}" for k, v in fill.most_common(3)) + ".")
    if again / minutes >= f["restarts_per_minute"]:
        n.append(f"{again} repeated words.")
    if m["long_sentences"]:
        n.append(f"{len(m['long_sentences'])} long sentence(s) over {f['long_sentence_words']} words.")
    return m


def session(data: dict, sentences: list[dict], spans: list, measured: dict) -> dict:
    index = {s["id"]: i for i, s in enumerate(sentences)}
    text = " ".join(s["text"] for b in data["beats"]
                    for s in sentences[index[b["first"]]: index[b["last"]] + 1])
    words = sum(m["words"] for m in measured.values())
    spoken = sum(m["spoken"] for m in measured.values())
    return {"wpm": round(words / spoken * 60) if spoken >= 5 else 0, "spoken": round(spoken, 1),
            "fillers": dict(fillers(text).most_common(6)), "restarts": restarts(text)}


def stat_line(m: dict) -> str:
    parts = [f"{m['wpm']} wpm" if m["wpm"] else "", f"lead-in {m['lead_in']:.0f} s" if m["lead_in"] >= 1 else "",
             f"longest silence {m['longest_silence']:.0f} s" if m["longest_silence"] >= 2 else "",
             "fillers: " + ", ".join(f"{k} x{v}" for k, v in m["fillers"].items()) if m["fillers"] else "",
             f"repeated words {m['restarts']}" if m["restarts"] else ""]
    return " | ".join(p for p in parts if p)


PICTURES = """- Picture: each beat names a contact sheet of frames. Use it to catch static screens or visual mismatches (area "picture") and return "screen" per beat.
"""

VIDEO_AUDIO = """- Video & Audio (attached directly): you are watching the video and listening to the audio. Use what \
you SEE to catch static menus or great visual moments (area "picture"). Use what you HEAR to catch energy drops, \
mumbling, volume swings, coughs, or game sound drowning voice (area "audio"). Also return "screen": a few words on what is shown.
"""

DEEP = """- Close look at one beat: be specific and also return "script": a tighter punchy version in the creator's own voice.
"""


def rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def prompt_beats(data: dict, sentences: list[dict], measured: dict, sheets: dict | None = None) -> str:
    index = {s["id"]: i for i, s in enumerate(sentences)}
    out = []
    for b in data["beats"]:
        if b["id"] not in measured:
            continue
        sents = sentences[index[b["first"]]: index[b["last"]] + 1]
        out.append(f"{b['id']} \"{b['title']}\" | {stat_line(measured[b['id']]) or 'no measurements'}"
                   f" | starts at {b['start_at']}")
        if (sheets or {}).get(b["id"]):
            out.append(f"contact sheet: {rel(sheets[b['id']])}")
        out.append(beats_mod.transcript_lines(sents))
        out.append("")
    return "\n".join(out)


def validate(reply: dict, data: dict, sentences: list[dict], max_tips: int = 3) -> dict:
    index = {s["id"]: i for i, s in enumerate(sentences)}
    known = {b["id"]: b for b in data["beats"]}
    out: dict = {}
    for item in reply.get("beats") or []:
        b = known.get(str(item.get("id", "")).upper()) if isinstance(item, dict) else None
        if not b or b["id"] in out:
            continue
        lo, hi = index[b["first"]], index[b["last"]]
        tips, kept = [], 0
        for t in item.get("tips") or []:
            text = str(t.get("tip", "")).strip() if isinstance(t, dict) else ""
            if not text or len(tips) >= max_tips:
                continue
            fix = t.get("fix") if t.get("fix") in FIXES else "resay"
            if fix == "keep":
                kept += 1
                if kept > 1:
                    continue
            ids = [s for s in t.get("sentences") or [] if s in index and lo <= index[s] <= hi]
            tips.append({"area": t.get("area") if t.get("area") in AREAS else "delivery", "fix": fix,
                         "sentences": sorted(set(ids), key=index.get), "tip": text[:600]})
        rework = item.get("rework") if item.get("rework") in REWORK else "none"
        if rework == "none" and any(t["fix"] != "keep" for t in tips):
            rework = "part"
        try:
            payoff = min(max(int(item.get("payoff", 2)), 1), 3)
        except (TypeError, ValueError):
            payoff = 2
        out[b["id"]] = {"verdict": str(item.get("verdict", "")).strip()[:400], "rework": rework,
                        "payoff": 0 if rework == "none" else payoff, "tips": tips,
                        "screen": str(item.get("screen", "")).strip()[:200],
                        "script": str(item.get("script", "")).strip()[:3000]}
    if not out:
        raise ValueError("no beat in the reply matches a beat id that was given")
    habits = []
    for h in reply.get("habits") or []:
        h = h if isinstance(h, dict) else {"text": h}
        text = str(h.get("text", "")).strip()[:400]
        if text:
            habits.append({"area": h.get("area") if h.get("area") in AREAS else "delivery", "text": text})
    return {"beats": out, "habits": habits[:5]}


def habit_text(h) -> str:
    return h["text"] if isinstance(h, dict) else str(h)


def make_prompt(data: dict, sentences: list[dict], measured: dict, cfg: dict, sheets: dict | None = None,
                deep: bool = False, memory: str = "", retry: str = "", video_mode: bool = False) -> str:
    has_visual = bool(sheets or video_mode)
    areas = [a for a in AREAS if (a != "picture" or has_visual) and (a != "audio" or video_mode)]
    extra = (' "screen": "...",' if has_visual else "") + (' "script": "...",' if deep else "")
    pic_block = VIDEO_AUDIO if video_mode else (PICTURES if sheets else "")
    ch = cfg.get("channel", {})
    return PROMPT.format(channel=ch.get("name", "My Channel"), niche=ch.get("niche", "gaming"),
                         retry=retry, pictures=pic_block, max_tips=6 if deep else 3,
                         areas=", ".join(areas), deep=DEEP if deep else "",
                         memory=f"\n{memory}\n" if memory else "", extra=extra,
                         beats=prompt_beats(data, sentences, measured, sheets))


def ask_model(data: dict, sentences: list[dict], measured: dict, cfg: dict, log=print, sheets: dict | None = None,
              model: str = "", deep: bool = False, memory: str = "", media: list | None = None,
              cache_dir: Path | None = None) -> dict | None:
    retry = ""
    video_mode = bool(media)
    for attempt in (1, 2):
        prompt = make_prompt(data, sentences, measured, cfg, sheets, deep, memory, retry, video_mode=video_mode)
        try:
            raw = beats_mod.run_model(cfg, prompt, model, read=bool(sheets), inputs=media,
                                      cache_dir=cache_dir, log=log)
            return validate(beats_mod.extract_json(raw), data, sentences, 6 if deep else 3)
        except (ValueError, OSError, beats_mod.subprocess.TimeoutExpired) as exc:
            log(f"  [feedback] attempt {attempt} failed: {exc}")
            retry = f"\nYour previous reply was rejected: {exc}. Fix that and return the full JSON again.\n"
    return None


def contact_sheets(data: dict, sentences: list[dict], folder: Path, meta: dict, cfg: dict, beat_ids: list[str],
                   n: int, cols: int, log=print) -> dict:
    index = {s["id"]: i for i, s in enumerate(sentences)}
    out = {}
    for b in data["beats"]:
        if b["id"] in beat_ids:
            got = frames.sheet(folder, meta, b, sentences[index[b["first"]]: index[b["last"]] + 1], n, cols)
            if got:
                out[b["id"]] = got
    return out


def model_name(cfg: dict, model: str) -> str:
    return llm.active_model(cfg, model)


def build(data: dict, sentences: list[dict], spans: list, cfg: dict, log=print, no_model: bool = False,
          folder: Path | None = None, meta: dict | None = None, model: str = "") -> dict:
    measured = {b["id"]: measure(b, sentences, spans, cfg) for b in data["beats"]}
    sheets, media = None, None
    if not no_model and cfg["feedback"]["frames"] and folder and meta:
        if llm.is_gemini(cfg):
            dur = float(meta.get("duration", 0.0))
            fps = 2 if dur <= 300 else 1
            clip = llm.make_review_clip(meta, folder, fps=fps, height=360, name=f"session_{fps}fps.mp4", log=log)
            media = [clip] if clip else None
        else:
            sheets = contact_sheets(data, sentences, folder, meta, cfg, list(measured),
                                    cfg["feedback"]["frames_per_beat"], 3, log)
    memory = coach.prompt_block(cfg, meta["id"]) if meta and not no_model else ""
    said = None if no_model else ask_model(data, sentences, measured, cfg, log, sheets, model,
                                           memory=memory, media=media, cache_dir=folder)
    out = {"made": datetime.now().isoformat(timespec="seconds"), "source": "model" if said else "measured",
           "model": model_name(cfg, model) if said else "", "pictures": bool(said and (sheets or media)),
           "video": bool(said and media),
           "session": session(data, sentences, spans, measured), "habits": (said or {}).get("habits", []), "beats": {}}
    for b in data["beats"]:
        tip = (said or {}).get("beats", {}).get(b["id"], {})
        out["beats"][b["id"]] = {"first": b["first"], "last": b["last"], "measured": measured[b["id"]],
                                 "verdict": tip.get("verdict", ""), "rework": tip.get("rework", ""),
                                 "payoff": tip.get("payoff", 0), "tips": tip.get("tips", []),
                                 "screen": tip.get("screen", "")}
    return out


def deepen(fb: dict, data: dict, beat_id: str, sentences: list[dict], spans: list, cfg: dict, folder: Path,
           meta: dict, model: str, log=print) -> bool:
    beat = next((b for b in data["beats"] if b["id"] == beat_id), None)
    if beat is None:
        raise ValueError(f"no beat {beat_id}")
    measured = {beat_id: measure(beat, sentences, spans, cfg)}
    sheets, media = None, None
    if cfg["feedback"]["frames"]:
        if llm.is_gemini(cfg):
            t0, t1 = beats_mod.window(sentences, beat["first"], beat["last"])
            clip = llm.make_review_clip(meta, folder, start=max(t0, 0.0), end=t1, fps=4, height=480,
                                        name=f"beat_{beat_id}_{beat['first']}_{beat['last']}.mp4", log=log)
            media = [clip] if clip else None
        else:
            sheets = contact_sheets(data, sentences, folder, meta, cfg, [beat_id], 24, 4, log)
    one = {**data, "beats": [beat]}
    said = ask_model(one, sentences, measured, cfg, log, sheets, model, deep=True,
                     memory=coach.prompt_block(cfg, meta["id"]), media=media, cache_dir=folder)
    got = (said or {}).get("beats", {}).get(beat_id)
    if not got:
        return False
    fb["beats"][beat_id] = {"first": beat["first"], "last": beat["last"], "measured": measured[beat_id],
                            **got, "deep": True, "video": bool(media), "model": model_name(cfg, model),
                            "made": datetime.now().isoformat(timespec="seconds")}
    return True


def for_beat(fb: dict | None, beat: dict) -> dict | None:
    got = (fb or {}).get("beats", {}).get(beat["id"])
    return got if got and (got["first"], got["last"]) == (beat["first"], beat["last"]) else None


FIX_WORD = {"resay": "re-say", "cut": "trim", "keep": "keep"}
PAYOFF_WORD = {3: ", high payoff", 2: ", some payoff", 1: ", low payoff"}
REWORK_WORD = {"all": "re-narrate", "part": "touch up", "none": "fine as-is", "": ""}


def text(rid: str, data: dict, fb: dict) -> str:
    s = fb["session"]
    out = [f"# Commentary feedback: {rid}", f"# Made {fb['made'][:16].replace('T', ' ')}.", "",
           f"Across the session: {s['wpm']} wpm over {beats_mod.span_len(s['spoken'])} of speech."]
    out += [f"- {habit_text(h)}" for h in fb["habits"]]
    out.append("")
    for b in data["beats"]:
        got = for_beat(fb, b)
        if not got:
            continue
        word = REWORK_WORD[got["rework"]] + PAYOFF_WORD.get(got.get("payoff", 0), "")
        out.append(f"{b['id']}  {b['title']}" + (f"   [{word}]" if word else ""))
        if got["verdict"]:
            out.append(f"  {got['verdict']}")
        if got.get("screen"):
            out.append(f"  on screen: {got['screen']}")
        for t in got["tips"]:
            ids = t["sentences"]
            where = (ids[0] if len(ids) == 1 else f"{ids[0]}..{ids[-1]}") if ids else "whole beat"
            out.append(f"  - {t['area']}, {FIX_WORD[t['fix']]} {where}: {t['tip']}")
        if got.get("script"):
            out += ["  suggested script:", *(f"    {line}" for line in got["script"].splitlines())]
        out.append("")
    return "\n".join(out)
