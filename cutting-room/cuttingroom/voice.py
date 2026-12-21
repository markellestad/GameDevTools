"""Re-recorded narration ("takes"): say it again, and it lands where the original was.

Nothing is typed to say where a take goes. The take is transcribed, its sentences are matched
to the original transcript by their words, and each matched stretch of the original is
replaced. The picture for that stretch is retimed to the new narration (edl.apply_takes).

A take can be any audio or video file: a recording made by `cr say`, a phone memo, or an OBS
recording of you just talking (best match for tone: same mic, same noise filter).
"""
from __future__ import annotations

import re
import subprocess
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from . import edl, ff, ingest

STOP = set("""the a an and or but so to of in on at for with is are was were be been it its this that
these those i you we they he she as by from just like really very kind sort um uh yeah okay ok well
right now then there here do does did have has had not no can will would could should if what when
which who how all some any more one two go going get got thing things actually basically""".split())


def tokens(text: str) -> list[str]:
    return [t for t in re.sub(r"[^a-z0-9' ]", " ", text.lower()).split() if t]


def similarity(a: list[str], b: list[str]) -> float:
    """0..1. The better of word-order similarity and shared content words (survives rephrasing)."""
    if not a or not b:
        return 0.0
    order = SequenceMatcher(None, a, b, autojunk=False).ratio()
    ca, cb = {t for t in a if t not in STOP and len(t) > 2}, {t for t in b if t not in STOP and len(t) > 2}
    shared = len(ca & cb) / len(ca | cb) if ca and cb else 0.0
    return max(order, shared)


def align(orig: list[dict], new: list[dict], threshold: float = 0.4, max_run: int = 3) -> list[tuple]:
    """Match take sentences to original sentences, in order.

    Returns (orig_first, orig_last, new_first, new_last, similarity) index runs. A run of up to
    three sentences on either side can match as one, because a re-read rarely pauses in the
    same places.
    """
    to, tn = [tokens(s["text"]) for s in orig], [tokens(s["text"]) for s in new]
    n, m = len(orig), len(new)
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    back: list[list[tuple | None]] = [[None] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        for j in range(m + 1):
            if i and best[i - 1][j] > best[i][j]:
                best[i][j], back[i][j] = best[i - 1][j], (i - 1, j, None)
            if j and best[i][j - 1] > best[i][j]:
                best[i][j], back[i][j] = best[i][j - 1], (i, j - 1, None)
            for a in range(1, min(max_run, i) + 1):
                for b in range(1, min(max_run, j) + 1):
                    wo = [t for k in range(i - a, i) for t in to[k]]
                    wn = [t for k in range(j - b, j) for t in tn[k]]
                    short = min(len(wo), len(wn))
                    sim = similarity(wo, wn)
                    if sim < threshold or (short < 3 and sim < 0.8):
                        continue
                    # Reward words in common, charge for words left over on either side. Scoring
                    # by similarity alone let a stray "Testing testing." get pulled into a match.
                    common = sum(blk.size for blk in SequenceMatcher(None, wo, wn, autojunk=False).get_matching_blocks())
                    shared = len({t for t in wo if t not in STOP and len(t) > 2} & {t for t in wn if t not in STOP and len(t) > 2})
                    gain = min(max(common, 1.5 * shared), short)
                    gain -= 0.25 * (len(wo) + len(wn) - 2 * gain)
                    if gain <= 0:
                        continue
                    score = best[i - a][j - b] + gain
                    if score > best[i][j]:
                        best[i][j], back[i][j] = score, (i - a, j - b, (i - a, i - 1, j - b, j - 1, round(sim, 2)))
    out, i, j = [], n, m
    while back[i][j] is not None:
        pi, pj, match = back[i][j]
        if match:
            out.append(match)
        i, j = pi, pj
    return out[::-1]


ALIGN_PROMPT = """You are placing a re-recorded narration into a video. The speaker first narrated a topic \
(ORIGINAL, sentences S...), then recorded it again (TAKE, sentences T1, T2, ...). In the take he may reword, \
merge or split sentences, skip some, or add remarks the original never had.

Match each stretch of the take to the stretch of the original it re-says. Match on meaning, not on a \
shared word: "the hull grows on its own" re-says "the ship expands automatically".

Rules
- A match is {{"take": [first, last], "orig": [first, last]}} (the same id twice for one sentence).
- Matches are in order in both lists and never overlap.
- A take sentence that re-says nothing in the original (a new remark, a false start, "testing") is in no match.
- An original sentence he did not re-say is in no match.
- If nothing in the take re-says the original, return no matches.

Return ONLY a JSON object, no prose and no code fence:
{{"matches": [{{"take": ["T1", "T2"], "orig": ["S201", "S203"]}}]}}

ORIGINAL
{orig}

TAKE
{take}
"""


def parse_alignment(reply: dict, orig: list[dict], new: list[dict]) -> list[tuple]:
    """The model's matches as align() returns them. Raises ValueError on anything out of order or unknown."""
    oi = {s["id"]: i for i, s in enumerate(orig)}
    ni = {f"T{k + 1}": k for k in range(len(new))}
    out: list[tuple] = []
    for m in reply.get("matches") or []:
        try:
            t0, t1 = (ni[str(x).upper()] for x in m["take"])
            o0, o1 = (oi[str(x).upper()] for x in m["orig"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"unknown or malformed ids in {m}") from None
        if t1 < t0 or o1 < o0:
            raise ValueError(f"a match runs backwards: {m}")
        if out and (t0 <= out[-1][3] or o0 <= out[-1][1]):
            raise ValueError(f"matches overlap or are out of order at {m}")
        wo = [t for s in orig[o0: o1 + 1] for t in tokens(s["text"])]
        wn = [t for s in new[t0: t1 + 1] for t in tokens(s["text"])]
        out.append((o0, o1, t0, t1, round(similarity(wo, wn), 2)))
    return out


def model_align(orig: list[dict], new: list[dict], cfg: dict, log=print) -> list[tuple] | None:
    """Matches decided by the model, reading both transcripts. None if it gave nothing usable."""
    from . import beats as beats_mod
    prompt = ALIGN_PROMPT.format(orig="\n".join(f"{s['id']} {s['text']}" for s in orig),
                                 take="\n".join(f"T{k + 1} {s['text']}" for k, s in enumerate(new)))
    for attempt in (1, 2):
        try:
            return parse_alignment(beats_mod.extract_json(beats_mod.run_model(cfg, prompt)), orig, new)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            log(f"  [placing] model attempt {attempt} failed: {exc}")
            prompt += f"\nYour previous reply was rejected: {exc}. Return the corrected JSON.\n"
    return None


def describe(matches: list[tuple], orig: list[dict]) -> str:
    """'T1-T2 -> S201-S203, T4 -> S205' for the log."""
    def rng(a: str, b: str) -> str:
        return a if a == b else f"{a}-{b}"
    return ", ".join(f"{rng(f'T{m[2] + 1}', f'T{m[3] + 1}')} -> {rng(orig[m[0]]['id'], orig[m[1]]['id'])}"
                     for m in matches) or "nothing"


def best_beat(take_sentences: list[dict], beats: list[dict], sentences: list[dict]) -> tuple[dict | None, float]:
    """The beat whose words the take shares most. Score is the share of the take's content words."""
    index = {s["id"]: i for i, s in enumerate(sentences)}
    mine = {t for s in take_sentences for t in tokens(s["text"]) if t not in STOP and len(t) > 2}
    if not mine:
        return None, 0.0
    scored = []
    for b in beats:
        theirs = {t for s in sentences[index[b["first"]]: index[b["last"]] + 1]
                  for t in tokens(s["text"]) if t not in STOP and len(t) > 2}
        scored.append((len(mine & theirs) / len(mine), b))
    score, beat = max(scored, key=lambda x: x[0])
    return (beat, score) if score >= 0.3 else (None, score)


def plan(orig: list[dict], new: list[dict], matches: list[tuple], file: str, stream: int, gain: float,
         whole: bool | None = None) -> dict:
    """Turn sentence matches into replacement pieces.

    whole=True: the take re-narrates everything from its first to its last match; original
    sentences it skipped in between are dropped. whole=False (a patch): each matched stretch is
    replaced on its own and everything else keeps the original voice. None decides by how much
    of the original the take re-said.
    """
    if not matches:
        return {"pieces": [], "whole": False, "coverage": 0.0, "skipped": [], "added": 0,
                "unused": [s["text"] for s in new]}
    matched_o = {k for m in matches for k in range(m[0], m[1] + 1)}
    said = sum(orig[k]["end"] - orig[k]["start"] for k in matched_o)
    coverage = said / max(sum(s["end"] - s["start"] for s in orig), 1e-6)
    if whole is None:
        whole = coverage >= 0.6
    groups: list[list[tuple]] = []
    for m in matches:
        prev = groups[-1][-1] if groups else None
        joined = prev is not None and (whole or (m[0] == prev[1] + 1 and
                                                 new[m[2]]["start"] - new[prev[3]]["end"] < 2.0))
        if joined:
            groups[-1].append(m)
        else:
            groups.append([m])
    pieces = []
    used_n: set[int] = set()
    for g in groups:
        for k, m in enumerate(g):
            last = k == len(g) - 1
            # A new sentence with no original (an added remark) rides with the piece before it.
            n_last = m[3]
            if last:
                nxt = next((x for x in matches if x[2] > m[3]), None)
                limit = nxt[2] if nxt else len(new)
                while n_last + 1 < limit and new[n_last + 1]["start"] - new[n_last]["end"] < 2.0:
                    n_last += 1
            # A whole-topic take may open with a line the original never had: keep it.
            n_first = m[2]
            if whole and g is groups[0] and k == 0:
                n_first = 0
            n_end = g[k + 1][2] - 1 if not last else n_last
            used_n |= set(range(n_first, n_end + 1))
            pieces.append({
                "file": file, "stream": stream, "gain": round(gain, 2),
                "src_in": round(orig[m[0]]["start"] - 0.1, 3),
                "src_out": round((orig[g[k + 1][0]]["start"] - 0.1) if not last else orig[m[1]]["end"] + 0.15, 3),
                "new_in": round(max(new[n_first]["start"] - 0.1, 0.0), 3),
                "new_out": round((new[g[k + 1][2]]["start"] - 0.1) if not last else new[n_last]["end"] + 0.2, 3),
                "orig": [orig[m[0]]["id"], orig[g[k + 1][0] - 1]["id"] if not last else orig[m[1]]["id"]],
                "text": " ".join(s["text"] for s in new[n_first: n_end + 1]),
                "sim": m[4], "fade_in": k == 0, "fade_out": last,
            })
    covered = set()
    for g in groups:
        covered |= set(range(g[0][0], g[-1][1] + 1))
    matched_n = {k for m in matches for k in range(m[2], m[3] + 1)}
    return {"pieces": pieces, "whole": whole, "coverage": round(coverage, 2),
            "skipped": [orig[k]["id"] for k in sorted(covered - matched_o)],
            "added": len(used_n - matched_n),
            "unused": [new[k]["text"] for k in range(len(new)) if k not in used_n]}


def plan_exact(orig: list[dict], first: int, last: int, new: list[dict], file: str, stream: int, gain: float) -> dict:
    """The take replaces exactly orig[first..last], with everything said in it. Nothing is matched.

    For when the speaker has said which sentences he means (picked in the app, or `cr say --only`).
    `sim` is still worked out, only so a take that shares no words with them can be pointed out.
    """
    if not new:
        return {"pieces": [], "whole": False, "exact": True, "coverage": 0.0, "skipped": [], "added": 0, "unused": []}
    was = [t for s in orig[first: last + 1] for t in tokens(s["text"])]
    now = [t for s in new for t in tokens(s["text"])]
    piece = {"file": file, "stream": stream, "gain": round(gain, 2),
             "src_in": round(orig[first]["start"] - 0.1, 3), "src_out": round(orig[last]["end"] + 0.15, 3),
             "new_in": round(max(new[0]["start"] - 0.1, 0.0), 3), "new_out": round(new[-1]["end"] + 0.2, 3),
             "orig": [orig[first]["id"], orig[last]["id"]], "text": " ".join(s["text"] for s in new),
             "sim": round(similarity(was, now), 2), "fade_in": True, "fade_out": True}
    said = sum(s["end"] - s["start"] for s in orig[first: last + 1])
    return {"pieces": [piece], "whole": False, "exact": True,
            "coverage": round(said / max(sum(s["end"] - s["start"] for s in orig), 1e-6), 2),
            "skipped": [], "added": 0, "unused": []}


def sentence_times(sentences: list[dict], words: list[dict], spans: list) -> list[dict]:
    """Sentences with start and end taken from words snapped onto real speech (see edl.snap_words)."""
    snapped = edl.snap_words(words, spans)
    return [{**s, "start": snapped[s["i0"]]["start"], "end": max(snapped[s["i1"]]["end"], snapped[s["i0"]]["start"] + 0.1)}
            for s in sentences]


def tighten_take(src: Path, stream: int, out: Path, cfg: dict, max_gap: float = 0.3) -> tuple[float, float]:
    """Write the take as mono 48 kHz with its long pauses shortened. Returns (seconds in, seconds out).

    Without this, a breath or a think in the middle of a take becomes dead air in the video,
    and the picture is slowed down to cover it (seen on the first simulated patch: a 2.4 s
    sentence came back as 5.5 s because the take had a pause in it).
    """
    import wave

    import numpy as np
    a = cfg["audio"]
    spans = ingest.speech_spans(ff.pcm(src, stream, 16000), 16000, a["vad_db"], a["min_silence"], a["pad"])
    x = ff.pcm(src, stream, 48000)
    parts, prev = [], None
    for s, e in spans:
        if prev is not None:
            keep = min(s - prev, max_gap) / 2
            parts += [x[int(prev * 48000): int((prev + keep) * 48000)], x[int((s - keep) * 48000): int(s * 48000)]]
        parts.append(x[int(s * 48000): int(e * 48000)])
        prev = e
    y = np.concatenate(parts) if parts else x
    with wave.open(str(out), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(48000)
        f.writeframes((np.clip(y, -1.0, 1.0) * 32767).astype("<i2").tobytes())
    return len(x) / 48000, len(y) / 48000


def read_take(path: Path, cfg: dict) -> dict:
    """Transcribe a take. Uses the mic stream when the file is a two-track OBS recording."""
    info = ff.probe(path)
    if info["n_audio"] < 1:
        raise ValueError(f"{path.name} has no audio")
    stream = cfg["audio"]["mic_stream"] if info["n_audio"] >= 2 else 0
    x = ff.pcm(path, stream)
    spans = ingest.speech_spans(x, 16000, cfg["audio"]["vad_db"], cfg["audio"]["min_silence"], cfg["audio"]["pad"])
    words = ingest.transcribe(x, cfg["transcribe"]["model"])
    spans = ingest.keep_spans_with_words(spans, words)
    sentences = sentence_times(ingest.split_sentences(words), words, spans)
    loud = ff.loudness(path, stream)
    gain = min(max(cfg["render"]["voice_lufs"] - loud, -20.0), 30.0) if loud is not None else 0.0
    return {"file": str(path), "stream": stream, "gain": gain, "words": words, "sentences": sentences,
            "seconds": round(info["duration"], 1)}


def merge(existing: list[dict], fresh: list[dict]) -> list[dict]:
    """A newer take wins wherever it covers the same stretch of the original."""
    kept = [p for p in existing
            if not any(p["src_in"] < f["src_out"] and f["src_in"] < p["src_out"] for f in fresh)]
    return sorted(kept + fresh, key=lambda p: p["src_in"])


# ------------------------------------------------------------------ recording

def mic_devices() -> list[str]:
    proc = ff.run(["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"], check=False)
    return re.findall(r'"([^"]+)" \(audio\)', proc.stderr)


def record(out: Path, device: str = "") -> None:
    """Record the microphone until Enter is pressed."""
    device = device or next(iter(mic_devices()), "")
    if not device:
        raise RuntimeError("no microphone is visible to ffmpeg. Record in OBS (or anything) and run:  cr say --last")
    out.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "dshow", "-i", f"audio={device}",
                             "-ac", "1", "-ar", "48000", str(out)], stdin=subprocess.PIPE)
    try:
        input(f"Recording from {device}. Press Enter to stop. ")
    finally:
        try:
            proc.communicate(b"q", timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def take_name() -> str:
    return f"take {datetime.now():%Y-%m-%d %H-%M-%S}.wav"
