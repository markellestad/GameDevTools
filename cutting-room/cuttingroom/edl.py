"""Edit decisions as data: segments of source time, in output order.

Nothing here touches a file. Output times are always computed from the segment list, never stored.
"""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Seg:
    src_in: float
    src_out: float
    speed: float = 1.0     # > 1 is a fast-forward
    voice: bool = True     # False: mic muted (fast-forward through silence)
    # Re-recorded narration: when `take` names an audio file, the original mic is muted and the
    # take plays from take_in for as long as this segment lasts. `hold` freezes the last frame.
    take: str = ""
    take_in: float = 0.0
    take_stream: int = 0
    take_gain: float = 0.0
    hold: float = 0.0
    fade_in: bool = True
    fade_out: bool = True

    def frames(self, fps: float) -> int:
        return max(int(round(((self.src_out - self.src_in) / self.speed + self.hold) * fps)), 0)

    def out_dur(self, fps: float) -> float:
        return self.frames(fps) / fps


def snap(t: float, fps: float) -> float:
    return round(t * fps) / fps


def clip_spans(spans: list, t0: float, t1: float) -> list[list[float]]:
    out = []
    for s, e in spans:
        s, e = max(s, t0), min(e, t1)
        if e - s > 0.05:
            out.append([s, e])
    return out


def tighten(spans: list, t0: float, t1: float, tcfg: dict, fps: float,
            speedup: bool = True, keep_gap: float | None = None) -> list[Seg]:
    """Speech spans inside [t0, t1] become segments.

    Pauses up to keep_gap stay as spoken. Longer silences are cut, except stretches of
    speedup_gap or more, which are kept as a fast-forward so the picture stays continuous.
    """
    sp = clip_spans(spans, t0, t1)
    if not sp:
        return []
    keep = tcfg["keep_gap"] if keep_gap is None else keep_gap
    merged = [list(sp[0])]
    for s, e in sp[1:]:
        if s - merged[-1][1] <= keep:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    segs: list[Seg] = []
    for i, (s, e) in enumerate(merged):
        segs.append(Seg(snap(s, fps), snap(e, fps)))
        if i + 1 == len(merged):
            break
        gap_start, gap_end = e, merged[i + 1][0]
        gap = gap_end - gap_start
        if not speedup or gap < tcfg["speedup_gap"]:
            continue
        speed = min(max(gap / tcfg["speedup_target"], 2.0), tcfg["speedup_max"])
        if gap / speed > tcfg["speedup_max_out"]:
            half = tcfg["speedup_max_out"] / 2 * speed  # source seconds kept at each end
            segs.append(Seg(snap(gap_start, fps), snap(gap_start + half, fps), speed, False))
            segs.append(Seg(snap(gap_end - half, fps), snap(gap_end, fps), speed, False))
        else:
            segs.append(Seg(snap(gap_start, fps), snap(gap_end, fps), speed, False))
    return [s for s in segs if s.frames(fps) >= 2]


def cut_out(segs: list[Seg], cuts: list, fps: float) -> list[Seg]:
    """Remove source stretches (stumbles) from a cut: the picture jumps, the game audio crossfades.

    Only normal-speed narrated segments are cut. A fast-forward or a take is left alone.
    """
    for a, b in sorted(cuts):
        a, b = snap(a, fps), snap(b, fps)
        if b <= a:
            continue
        out: list[Seg] = []
        for s in segs:
            if s.take or s.speed != 1.0 or s.src_out <= a or s.src_in >= b:
                out.append(s)
                continue
            if s.src_in < a:
                out.append(replace(s, src_out=a))
            if s.src_out > b:
                out.append(replace(s, src_in=b))
        segs = out
    return [s for s in segs if s.frames(fps) >= 2]


def apply_takes(segs: list[Seg], pieces: list[dict], fps: float,
                slowest: float = 0.5, fastest: float = 2.0) -> list[Seg]:
    """Swap re-recorded narration into a cut.

    Each piece says: the source stretch [src_in, src_out) is now narrated by a take, from new_in
    to new_out in the take's own file. The picture already chosen for that stretch is kept and
    retimed to last as long as the new narration, between `slowest` and `fastest` times normal
    speed. Past those limits the picture's last frame is held, or its tail is dropped.

    `segs` must be in source order (one beat or one window), which is how the cuts build them.
    """
    for p in sorted(pieces, key=lambda p: p["src_in"]):
        a, b = snap(p["src_in"], fps), snap(p["src_out"], fps)
        before, inside, after = [], [], []
        for s in segs:
            if s.take or s.src_out <= a:
                (after if inside or s.src_in >= b else before).append(s)
            elif s.src_in >= b:
                after.append(s)
            else:
                if s.src_in < a:
                    before.append(replace(s, src_out=a))
                inside.append(replace(s, src_in=max(s.src_in, a), src_out=min(s.src_out, b)))
                if s.src_out > b:
                    after.append(replace(s, src_in=b))
        if not inside:
            if not (segs and segs[0].src_in <= a and b <= segs[-1].src_out):
                continue   # the piece is outside this cut
            inside = [Seg(a, b)]
        inside = [s for s in inside if s.frames(fps) >= 1]
        new_dur = p["new_out"] - p["new_in"]
        pool = sum(s.out_dur(fps) for s in inside)
        if pool <= 0 or new_dur <= 0:
            continue
        stretch = min(max(new_dur / pool, 1.0 / fastest), 1.0 / slowest)   # how much longer the picture runs
        placed: list[Seg] = []
        t = 0.0
        for s in inside:
            if t >= new_dur - 0.5 / fps:
                break                                                     # narration is over: drop the rest
            s = replace(s, speed=s.speed / stretch, voice=False, take=p["file"], take_in=p["new_in"] + t,
                        take_stream=p.get("stream", 0), take_gain=p.get("gain", 0.0),
                        fade_in=False, fade_out=False)
            if t + s.out_dur(fps) > new_dur:                              # trim the picture to the narration
                s = replace(s, src_out=snap(s.src_in + (new_dur - t) * s.speed, fps))
            if s.frames(fps) < 1:
                break
            placed.append(s)
            t += s.out_dur(fps)
        if not placed:
            continue
        if new_dur - t > 0.5 / fps:                                       # narration outlasts the picture
            placed[-1] = replace(placed[-1], hold=new_dur - t)
        placed[0] = replace(placed[0], fade_in=p.get("fade_in", True))
        placed[-1] = replace(placed[-1], fade_out=p.get("fade_out", True))
        segs = [s for s in before if s.frames(fps) >= 2] + placed + [s for s in after if s.frames(fps) >= 2]
    return segs


def bed_runs(segs: list[Seg], fps: float, xfade: float, src_len: float) -> list[dict]:
    """Where the game audio under a cut comes from, as a layer of its own.

    The picture is cut hard and fast-forwarded; the game audio is not. Each run is a stretch of
    source audio played at normal speed, and neighbouring runs overlap by `xfade` seconds so one
    fades out while the next fades in.
    - Under a normal segment it is the audio that belongs to that picture.
    - Under a fast-forward it is never sped up: the first half carries on from the segment
      before, the second half leads into the segment after, and the jump between them sits in
      the middle of the fast-forward, where the picture is visibly skipping anyway.
    Returns [{"out", "src", "len", "fade_in", "fade_out"}], all in seconds.
    """
    pieces: list[list[float]] = []
    t, i = 0.0, 0
    while i < len(segs):
        s = segs[i]
        if s.speed > 1.0 and not s.take:
            j = i
            while j < len(segs) and segs[j].speed > 1.0 and not segs[j].take:
                j += 1
            d = sum(x.out_dur(fps) for x in segs[i:j])
            pieces += [[t, s.src_in, d / 2], [t + d / 2, segs[j - 1].src_out - d / 2, d / 2]]
            t, i = t + d, j
        else:
            d = s.out_dur(fps)
            pieces.append([t, s.src_in, d])
            t, i = t + d, i + 1
    runs: list[list[float]] = []
    for at, src, d in pieces:
        if d <= 0:
            continue
        if runs and abs(runs[-1][1] + runs[-1][2] - src) < 1.5 / fps:
            runs[-1][2] += d                      # carries straight on in the source: no seam at all
        else:
            runs.append([at, src, d])
    out, h = [], max(xfade, 0.0) / 2
    for k, (at, src, d) in enumerate(runs):
        pre = 0.0 if k == 0 else min(h, src, at)
        post = 0.0 if k == len(runs) - 1 else min(h, max(src_len - (src + d), 0.0))
        out.append({"out": at - pre, "src": src - pre, "len": d + pre + post,
                    "fade_in": 2 * pre, "fade_out": 2 * post})
    return out


def out_starts(segs: list[Seg], fps: float) -> list[float]:
    starts, t = [], 0.0
    for s in segs:
        starts.append(t)
        t += s.out_dur(fps)
    return starts


def total(segs: list[Seg], fps: float) -> float:
    return sum(s.out_dur(fps) for s in segs)


def map_time(segs: list[Seg], fps: float, t: float, start_index: int = 0) -> float:
    """Source time -> output time, searching from start_index (a cut may revisit source time).

    A time that was cut maps to the start of the next kept segment.
    """
    starts = out_starts(segs, fps)
    for i in range(start_index, len(segs)):
        s = segs[i]
        if t < s.src_in:
            return starts[i]
        if t < s.src_out:
            return starts[i] + (t - s.src_in) / s.speed
    return total(segs, fps)


def chapters(marks: list[tuple[float, str]], length: float) -> list[tuple[float, str]]:
    """YouTube chapter rules: first at 0:00, each at least 10 s, at least three or none at all."""
    marks = sorted(marks)
    if not marks:
        return []
    marks[0] = (0.0, marks[0][1])
    kept: list[tuple[float, str]] = []
    for t, title in marks:
        if kept and t - kept[-1][0] < 10.0:
            continue  # too close to the previous chapter: fold into it
        kept.append((t, title))
    while len(kept) > 1 and length - kept[-1][0] < 10.0:
        kept.pop()
    return kept if len(kept) >= 3 else []


def snap_words(words: list[dict], spans: list, reach: float = 1.0) -> list[dict]:
    """Move a word that Whisper timed into silence onto the edge of the speech it belongs to.

    Measured on the Nov 11 recording: "So" was timed 11.64-12.14 s while the mic energy for
    that phrase starts at 12.36 s, so the caption lost the word. Only words whose midpoint is
    in silence move; a word inside any speech span is left alone.
    """
    if not spans:
        return words
    from bisect import bisect_right
    starts = [s for s, _ in spans]
    out = []
    for w in words:
        mid = (w["start"] + w["end"]) / 2
        i = bisect_right(starts, mid) - 1
        if i >= 0 and mid <= spans[i][1]:
            out.append(w)
            continue
        near = []
        if i >= 0:
            near.append((mid - spans[i][1], spans[i], False))
        if i + 1 < len(spans):
            near.append((spans[i + 1][0] - mid, spans[i + 1], True))
        dist, span, before = min(near, key=lambda c: c[0])
        if dist > reach:
            out.append(w)
            continue
        dur = min(max(w["end"] - w["start"], 0.1), 0.4)
        a = span[0] if before else span[1] - dur
        out.append({**w, "start": round(a, 3), "end": round(a + dur, 3)})
    return out


def caption_cues(words: list[dict], segs: list[Seg], fps: float, max_chars: int = 60,
                 max_dur: float = 5.0, max_words: int = 0,
                 take_words: dict | None = None, skip: set | None = None) -> list[tuple[float, float, str]]:
    """Words mapped onto the cut's timeline, grouped into caption cues.

    A segment narrated by a take is captioned from that take's own transcript (take_words maps
    a take file to its words). Words whose index is in `skip` (cut out as stumbles) are never shown.
    """
    starts = out_starts(segs, fps)
    placed: list[tuple[float, float, str]] = []
    used: set[int] = set(skip or ())
    edge = 0.1  # frame snapping can leave a word's midpoint just outside its segment
    for i, seg in enumerate(segs):
        if seg.take:
            end = seg.take_in + seg.out_dur(fps)
            for w in (take_words or {}).get(seg.take, []):
                mid = (w["start"] + w["end"]) / 2
                if seg.take_in <= mid < end:
                    a = starts[i] + max(w["start"], seg.take_in) - seg.take_in
                    b = starts[i] + min(w["end"], end) - seg.take_in
                    placed.append((a, max(b, a + 0.05), w["word"]))
            continue
        if not seg.voice or seg.speed != 1.0:
            continue
        for n, w in enumerate(words):
            mid = (w["start"] + w["end"]) / 2
            if n not in used and seg.src_in - edge <= mid < seg.src_out + edge:
                used.add(n)
                a = starts[i] + min(max(w["start"], seg.src_in), seg.src_out - 0.05) - seg.src_in
                b = starts[i] + min(max(w["end"], seg.src_in), seg.src_out) - seg.src_in
                placed.append((a, max(b, a + 0.05), w["word"]))
    cues: list[tuple[float, float, str]] = []
    cur: list[tuple[float, float, str]] = []

    def flush() -> None:
        if cur:
            cues.append((cur[0][0], cur[-1][1], " ".join(w[2] for w in cur)))
            cur.clear()

    for a, b, text in placed:
        if cur:
            length = sum(len(w[2]) + 1 for w in cur) + len(text)
            if (length > max_chars or a - cur[-1][1] > 0.7 or b - cur[0][0] > max_dur
                    or cur[-1][2][-1:] in ".?!" or (max_words and len(cur) >= max_words)):
                flush()
        cur.append((a, b, text))
    flush()
    fixed = []
    for i, (a, b, text) in enumerate(cues):  # no overlaps, readable minimum
        nxt = cues[i + 1][0] if i + 1 < len(cues) else b + 1.0
        fixed.append((a, min(max(b, a + 0.6), nxt), text))
    return fixed
