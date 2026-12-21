"""Stumbles: false starts, repeats and dangling fillers, cut out of the narration at word timings.

The model reads the transcript and names, for each stumble, the sentence and the exact words to
remove. It never gives a time. Those words are found in the sentence's own word list and the cut
runs from halfway into the pause before the first of them to halfway into the pause after the
last, so it lands between words, never inside one. A cut that cannot be found word for word, that
would remove a whole sentence, or that is longer than the limit is dropped, not guessed at.

Cuts are written to stumbles.json and applied to every cut unless switched off one by one.
"""
from __future__ import annotations

import re
from datetime import datetime

from . import beats as beats_mod
from . import edl

PROMPT = """You are cleaning up the commentary of an unscripted stream/video recording for "{channel}" ({niche}). \
Find the STUMBLES: words a careful video editor would cut so a line plays cleanly, without changing \
anything that is said.

Cut only
- false starts: a phrase they abandon and start again. "so the play, the, what happens is we push": \
cut "so the play, the,".
- immediate repeats: "I I think" (cut one "I"), "the the".
- the wrong half of a self-correction: "the left, the right panel": cut "the left,".
- a dangling filler between clauses or at the start of a sentence ("um", "uh", "you know", "so yeah", \
"I mean") only when nothing is lost without it.

Never cut
- anything that carries information, even if it is wordy or rambling (that calls for a re-record, not a cut)
- a whole sentence
- casual words that are simply how he talks ("kind of", "I think", "basically", "so") unless they are part \
of a stumble
- more than {max_words} words in one cut
{notes}
For each cut give the sentence id, the exact words to remove copied character for character from that \
sentence (keep its punctuation), and the reason in two or three words.

Return ONLY a JSON object, no prose and no code fence:
{{"cuts": [{{"sentence": "S012", "words": "so the ship, the,", "why": "false start"}}]}}
{retry}
Transcript
{transcript}
"""


def norm(word: str) -> str:
    return re.sub(r"[^a-z0-9']", "", word.lower().replace("’", "'"))


def locate(cut_words: str, sentence: dict, words: list[dict]) -> tuple[int, int] | None:
    """Word indexes (into the recording's word list) of these words inside the sentence, or None.

    When the words occur more than once, the first occurrence that is followed by the same words
    again (a repeat) wins, else the first one.
    """
    want = [t for t in (norm(w) for w in cut_words.split()) if t]
    if not want:
        return None
    lo, hi = sentence["i0"], sentence["i1"]
    have = [norm(words[k]["word"]) for k in range(lo, hi + 1)]
    n = len(want)
    hits = [k for k in range(len(have) - n + 1) if have[k: k + n] == want]
    if not hits:
        return None
    repeat = [k for k in hits if have[k + n: k + 2 * n] == want]
    k = (repeat or hits)[0]
    return lo + k, lo + k + n - 1


REACH = 3.0        # seconds a cut edge may move away from the word timing to find the quiet


def windows(i: int, j: int, snapped: list[dict]) -> tuple[tuple[float, float], tuple[float, float]]:
    """Where each edge of a cut may fall: between the word before and the first cut word, and between
    the last cut word and the word after. Neighbours are taken across sentence boundaries, and a
    little way into the cut words, because Whisper often times a word late or as zero length (seen:
    "that" timed at 798.92 s while the mic shows speech from 797.5 s)."""
    w = snapped
    s_lo = w[i - 1]["end"] if i > 0 else w[i]["start"] - REACH
    s_hi = w[i]["start"] + 0.1
    e_lo = w[j]["end"] - 0.1
    e_hi = w[j + 1]["start"] if j + 1 < len(w) else w[j]["end"] + REACH
    s_lo, e_hi = max(s_lo, w[i]["start"] - REACH), min(e_hi, w[j]["end"] + REACH)
    return (s_lo, max(s_hi, s_lo)), (e_lo, max(e_hi, e_lo))


DIP_DB = 15.0      # a cut edge must be at least this far below the speech around it


def _frames_db(x, rate: int):
    import numpy as np
    win, hop = int(0.02 * rate), int(0.005 * rate)
    if len(x) < win + hop:
        return np.zeros(0), win, hop
    frames = np.lib.stride_tricks.sliding_window_view(x, win)[::hop]
    return 20 * np.log10(np.sqrt((frames.astype(np.float64) ** 2).mean(axis=1)) + 1e-9), win, hop


def quietest(x, rate: int, t0: float, lo: float, hi: float, late: bool) -> tuple[float, float] | None:
    """(time, level in dB) of the quietest 20 ms in [lo, hi] of audio x that starts at t0. Among frames
    within 3 dB of the quietest, the one nearest the cut words: the latest for a start edge, the
    earliest for an end edge."""
    import numpy as np
    a, b = max(int((lo - t0) * rate), 0), min(int((hi - t0) * rate), len(x))
    db, win, hop = _frames_db(x[a:b], rate)
    if not len(db):
        return None
    near = np.flatnonzero(db <= db.min() + 3.0)
    k = int(near[-1] if late else near[0])
    return t0 + (a + k * hop + win / 2) / rate, float(db[k])


def times(i: int, j: int, snapped: list[dict], audio=None) -> tuple[float, float, str]:
    """Where to cut so the edit falls in the quiet either side, never inside a word.

    With the mic audio (audio(start, length) -> mono samples at 16 kHz) each edge goes to the
    quietest point of its window, and must be a real dip: DIP_DB below the loud end of the speech
    around it. Returns (start, end, problem); problem is "" when the cut is safe to make. Without
    audio, halfway into the pause by the word timings.
    """
    import numpy as np
    (s_lo, s_hi), (e_lo, e_hi) = windows(i, j, snapped)
    w = snapped
    start = (max(s_lo, w[i]["start"] - 0.3) + w[i]["start"]) / 2 if i > 0 else w[i]["start"] - 0.04
    end = (w[j]["end"] + min(e_hi, w[j]["end"] + 0.3)) / 2
    problem = ""
    if audio is not None:
        try:
            x = audio(s_lo, e_hi - s_lo)
        except Exception:      # no audio: the timing estimate stands
            x = None
        if x is not None and len(x):
            db, _, _ = _frames_db(x, 16000)
            loud = float(np.percentile(db, 90)) if len(db) else 0.0
            a = quietest(x, 16000, s_lo, s_lo, s_hi, late=True)
            b = quietest(x, 16000, s_lo, e_lo, e_hi, late=False)
            if a is None or b is None or a[1] > loud - DIP_DB or b[1] > loud - DIP_DB:
                problem = "no pause on the mic to cut at"
            else:
                start, end = a[0], b[0]
    return round(start, 3), round(max(end, start + 0.1), 3), problem


def mic_reader(meta: dict):
    """audio(start, length) for the recording's mic track, mono 16 kHz float."""
    from . import ff
    stream = meta.get("mic_stream", 1) if meta.get("n_audio", 0) >= 2 else 0

    def read(start: float, length: float):
        return ff.pcm_stereo(meta["source"], stream, max(start, 0.0), length, 16000).mean(axis=1) / 32768.0
    return read


def validate(reply: dict, sentences: list[dict], words: list[dict], spans: list, max_words: int,
             audio=None) -> tuple[list[dict], list[str]]:
    """Cuts that can be found word for word. Returns (cuts, reasons the others were dropped)."""
    by_id = {s["id"]: s for s in sentences}
    snapped = edl.snap_words(words, spans)
    cuts, dropped = [], []
    for c in reply.get("cuts") or []:
        if not isinstance(c, dict):
            continue
        sid, text = str(c.get("sentence", "")).upper(), str(c.get("words", "")).strip()
        s = by_id.get(sid)
        where = locate(text, s, words) if s else None
        if where is None:
            dropped.append(f"{sid} \"{text[:40]}\": not found in that sentence")
            continue
        i, j = where
        if j - i + 1 > max_words:
            dropped.append(f"{sid} \"{text[:40]}\": longer than {max_words} words")
            continue
        if i == s["i0"] and j == s["i1"]:
            dropped.append(f"{sid}: would remove the whole sentence")
            continue
        if any(not (j < x["i0"] or i > x["i1"]) for x in cuts if x["sentence"] == sid):
            continue                                           # overlaps a cut already kept
        a, b, problem = times(i, j, snapped, audio)
        if problem:
            dropped.append(f"{sid} \"{text[:40]}\": {problem}")
            continue
        cuts.append({"sentence": sid, "words": " ".join(words[k]["word"] for k in range(i, j + 1)),
                     "why": str(c.get("why", "")).strip()[:40], "i0": i, "i1": j, "start": a, "end": b, "on": True})
    cuts.sort(key=lambda x: x["start"])
    for n, x in enumerate(cuts, 1):
        x["id"] = f"X{n:03d}"
    return cuts, dropped


def find(sentences: list[dict], words: list[dict], spans: list, cfg: dict, notes: str = "", log=print,
         audio=None) -> dict:
    """Ask the model for stumbles over the whole transcript. Two tries; an empty list if both fail."""
    max_words = cfg["stumbles"]["max_words"]
    retry = ""
    for attempt in (1, 2):
        ch = cfg.get("channel", {})
        prompt = PROMPT.format(channel=ch.get("name", "the creator"), niche=ch.get("niche", "gaming"),
                               max_words=max_words, retry=retry,
                               notes=f"\nCreator preferences (follow them):\n{notes}\n" if notes else "",
                               transcript="\n".join(f"{s['id']} {s['text']}" for s in sentences))
        try:
            reply = beats_mod.extract_json(beats_mod.run_model(cfg, prompt))
            cuts, dropped = validate(reply, sentences, words, spans, max_words, audio)
            for d in dropped:
                log(f"  [stumbles] dropped {d}")
            return {"made": datetime.now().isoformat(timespec="seconds"), "source": "model", "cuts": cuts}
        except (ValueError, OSError, beats_mod.subprocess.TimeoutExpired) as exc:
            log(f"  [stumbles] attempt {attempt} failed: {exc}")
            retry = f"\nYour previous reply was rejected: {exc}. Return the corrected JSON.\n"
    return {"made": datetime.now().isoformat(timespec="seconds"), "source": "none", "cuts": []}


def active(data: dict | None, pieces: list[dict], cfg: dict) -> list[tuple[float, float]]:
    """The (start, end) source times to cut: switched on, and not inside re-recorded narration."""
    if not data or not cfg["stumbles"]["apply"]:
        return []
    return [(c["start"], c["end"]) for c in data.get("cuts", []) if c.get("on", True)
            and not any(p["src_in"] < c["end"] and c["start"] < p["src_out"] for p in pieces)]


def saved(data: dict | None) -> float:
    return round(sum(c["end"] - c["start"] for c in (data or {}).get("cuts", []) if c.get("on", True)), 1)
