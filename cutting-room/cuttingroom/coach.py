"""The coach's memory: what the speaker has said about the feedback, and how each session measured.

One file, coach/memory.json, kept across recordings (never deleted with a library folder):
- notes:    things he has told the coach ("hedging is fine in casual topics"). Every model call
            that judges his narration is given them.
- verdicts: tips he marked right or wrong, with an optional reason. The most recent ones are
            given to the model as examples of what he does and does not want flagged.
- sessions: one row of measurements per recording (pace, filler rates, restarts, lead-ins,
            stumbles, tips by area), so a habit is counted over time and not judged from one clip.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

RECENT = 5          # sessions a new one is compared with


def path(cfg: dict) -> Path:
    return cfg["paths"]["coach"] / "memory.json"


def load(cfg: dict) -> dict:
    p = path(cfg)
    try:
        mem = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        mem = {}
    mem.setdefault("notes", [])
    mem.setdefault("verdicts", [])
    mem.setdefault("sessions", {})
    return mem


def save(cfg: dict, mem: dict) -> None:
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(mem, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ------------------------------------------------------------------ notes and verdicts

def add_note(cfg: dict, text: str) -> dict:
    text = " ".join(text.split())[:500]
    if not text:
        raise ValueError("an empty note")
    mem = load(cfg)
    mem["notes"].append({"at": _now(), "text": text})
    save(cfg, mem)
    return mem


def drop_note(cfg: dict, n: int) -> dict:
    mem = load(cfg)
    if not 0 <= n < len(mem["notes"]):
        raise ValueError("no such note")
    mem["notes"].pop(n)
    save(cfg, mem)
    return mem


def tip_key(rec: str, beat: str, tip: dict) -> str:
    return f"{rec}/{beat}/{tip.get('fix', '')}/{tip.get('tip', '')[:80]}"


def set_verdict(cfg: dict, rec: str, beat: str, tip: dict, verdict: str, why: str = "") -> dict:
    """agree / disagree / '' (take it back). The tip itself is copied in, so it survives a re-ask."""
    if verdict not in ("agree", "disagree", ""):
        raise ValueError("verdict is agree or disagree")
    mem = load(cfg)
    key = tip_key(rec, beat, tip)
    mem["verdicts"] = [v for v in mem["verdicts"] if v["key"] != key]
    if verdict:
        mem["verdicts"].append({"key": key, "at": _now(), "rec": rec, "beat": beat, "area": tip.get("area", ""),
                                "fix": tip.get("fix", ""), "tip": tip.get("tip", "")[:600],
                                "verdict": verdict, "why": " ".join(why.split())[:300]})
    save(cfg, mem)
    return mem


def verdicts_for(mem: dict, rec: str) -> dict:
    """{key: verdict} for one recording, for the page."""
    return {v["key"]: {"verdict": v["verdict"], "why": v["why"]} for v in mem["verdicts"] if v["rec"] == rec}


# ------------------------------------------------------------------ sessions

def record_feedback(cfg: dict, rid: str, date: str, fb: dict) -> None:
    """One session's measurements, from its feedback (replaces an older row for the same recording)."""
    mem = load(cfg)
    s = fb["session"]
    beats = fb["beats"].values()
    minutes = max(s["spoken"] / 60, 0.25)
    leads = [b["measured"]["lead_in"] for b in beats]
    row = mem["sessions"].get(rid, {})
    row.update({
        "date": date, "minutes": round(s["spoken"] / 60, 1), "wpm": s["wpm"],
        "fillers_per_min": {k: round(v / minutes, 2) for k, v in s["fillers"].items()},
        "restarts_per_min": round(s["restarts"] / minutes, 2),
        "lead_in_avg": round(sum(leads) / len(leads), 1) if leads else 0.0,
        "long_lead_ins": sum(b["measured"]["lead_in"] >= cfg["feedback"]["lead_in"] for b in beats),
        "long_silences": sum(b["measured"]["longest_silence"] >= cfg["feedback"]["silence"] for b in beats),
        "beats": len(fb["beats"]),
        "rework": dict(Counter(b["rework"] or "none" for b in beats)),
        "tips_by_area": dict(Counter(t["area"] for b in beats for t in b["tips"] if t["fix"] != "keep")),
        "habit_areas": dict(Counter(h["area"] for h in fb.get("habits", []) if isinstance(h, dict))),
        "model": fb.get("model", ""),
    })
    if row.get("stumbles") is not None and row["minutes"]:      # stumbles were found before the feedback
        row["stumbles_per_min"] = round(row["stumbles"] / row["minutes"], 2)
    mem["sessions"][rid] = row
    save(cfg, mem)


def record_stumbles(cfg: dict, rid: str, found: dict) -> None:
    if found.get("source") != "model":
        return
    mem = load(cfg)
    row = mem["sessions"].setdefault(rid, {"date": rid[:10]})
    minutes = row.get("minutes") or 0
    row["stumbles"] = len(found["cuts"])
    row["stumbles_by_kind"] = dict(Counter((c["why"] or "other").lower() for c in found["cuts"]))
    row["stumbles_per_min"] = round(len(found["cuts"]) / minutes, 2) if minutes else None
    save(cfg, mem)


def _before(mem: dict, rid: str) -> list[dict]:
    me = mem["sessions"].get(rid, {}).get("date", rid[:10])
    rows = sorted(((r.get("date", k[:10]), k, r) for k, r in mem["sessions"].items() if k != rid), reverse=True)
    return [r for d, _, r in rows if d <= me and r.get("minutes")][:RECENT]


def _avg(rows: list[dict], get) -> float | None:
    vals = [v for v in (get(r) for r in rows) if v is not None]
    return sum(vals) / len(vals) if vals else None


def trends(mem: dict, rid: str) -> list[str]:
    """This session against the average of the ones before it, in plain lines. Empty until there are some."""
    me = mem["sessions"].get(rid)
    rows = _before(mem, rid)
    if not me or not rows:
        return []
    n = len(rows)
    out = []

    def line(label: str, now, then, unit: str = "", lower_is_better: bool = True, fmt: str = "{:.1f}") -> None:
        if now is None or then is None:
            return
        if abs(now - then) < max(abs(then) * 0.1, 0.05):
            word, tag = "about the same as", ""
        else:
            word = "down from" if now < then else "up from"
            tag = " (better)" if (now < then) == lower_is_better else " (worse)"
        out.append(f"{label}: {fmt.format(now)}{unit}{tag}, {word} {fmt.format(then)}{unit} "
                   f"over your last {n} session{'s' * (n > 1)}")

    line("Pace", me.get("wpm"), _avg(rows, lambda r: r.get("wpm")), " wpm", lower_is_better=False, fmt="{:.0f}")
    fill_now = sum(me.get("fillers_per_min", {}).values())
    line("Filler phrases", fill_now, _avg(rows, lambda r: sum(r.get("fillers_per_min", {}).values())), " a minute")
    line("Repeated words", me.get("restarts_per_min"), _avg(rows, lambda r: r.get("restarts_per_min")), " a minute", fmt="{:.2f}")
    line("Stumbles cut", me.get("stumbles_per_min"), _avg(rows, lambda r: r.get("stumbles_per_min")), " a minute", fmt="{:.2f}")
    line("Topics with a slow start", me.get("long_lead_ins"), _avg(rows, lambda r: r.get("long_lead_ins")), fmt="{:.0f}")
    return out


def recurring(mem: dict, rid: str) -> list[str]:
    """What keeps coming up across sessions: filler phrases and tip areas, counted per session."""
    rows = [mem["sessions"][rid]] + _before(mem, rid) if rid in mem["sessions"] else _before(mem, rid)
    if len(rows) < 2:
        return []
    n = len(rows)
    fill = Counter(k for r in rows for k, v in r.get("fillers_per_min", {}).items() if v >= 0.5)
    area = Counter(k for r in rows for k, v in r.get("tips_by_area", {}).items() if v >= 2)
    out = [f"\"{k}\" at half a minute or more in {c} of your last {n} sessions" for k, c in fill.most_common(3) if c >= 2]
    out += [f"{k} tips in at least two topics in {c} of your last {n} sessions" for k, c in area.most_common(3) if c >= 2]
    return out


# ------------------------------------------------------------------ for the model

def notes_text(cfg: dict) -> str:
    return "\n".join(f"- {n['text']}" for n in load(cfg)["notes"])


def prompt_block(cfg: dict, rid: str, max_examples: int = 12) -> str:
    """What the coach knows from before, for the feedback prompt. Empty when it knows nothing yet."""
    mem = load(cfg)
    parts = []
    if mem["notes"]:
        parts.append("What he has told you about your feedback (follow it):\n" + notes_text(cfg))
    picked = [v for v in reversed(mem["verdicts"]) if v["rec"] != rid][:max_examples]
    if picked:
        parts.append("Tips you gave before that he judged (learn from them; do not repeat a kind he marked wrong):\n"
                     + "\n".join(f"- {'RIGHT' if v['verdict'] == 'agree' else 'WRONG'} ({v['area']}, {v['fix']}): "
                                 f"{v['tip'][:200]}" + (f"  His reason: {v['why']}" if v["why"] else "")
                                 for v in picked))
    past = recurring(mem, rid) + trends(mem, rid)
    if past:
        parts.append("Measured over his past sessions (use it to say whether a habit is improving, "
                     "persistent or new):\n" + "\n".join(f"- {x}" for x in past))
    return "\n\n".join(parts)
