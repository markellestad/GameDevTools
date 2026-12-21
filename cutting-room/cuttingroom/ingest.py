"""Ingest: one recording or Twitch clip in, one library folder out (meta, words, sentences, spans, thumb).

Read-only on the source files. Safe to re-run: unchanged files are skipped.
Automatically detects:
- `audio_mode`: 'separate' (clean 2-track OBS), 'bleed' (correlated tracks), 'mixed' (single-track VOD/clip), 'silent'
- `is_clip`: True when a recording is <= [clips] max_seconds (default 90s), routing it into the
  Twitch Clips -> Shorts batch factory & Weekly Clip Compilation instead of skipping it as too short!
"""
from __future__ import annotations

import json
import os
import re
import site
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import ff

VERSION = 3
VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".webm"}
OBS_STAMP = re.compile(r"(\d{4})-(\d{2})-(\d{2})[ _](\d{2})-(\d{2})-(\d{2})")


# ------------------------------------------------------------------ identity

def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def rec_id(path: Path) -> str:
    stem = path.stem
    m = OBS_STAMP.search(stem)
    if not m:
        return slug(stem) or "recording"
    rest = slug(stem[:m.start()] + " " + stem[m.end():])
    base = "{}-{}-{}_{}-{}-{}".format(*m.groups())
    return f"{base}_{rest}" if rest else base


def start_time(path: Path, duration: float) -> datetime:
    m = OBS_STAMP.search(path.stem)
    if m:
        try:
            return datetime(*(int(g) for g in m.groups()))
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime) - timedelta(seconds=duration)


def find_sources(cfg: dict) -> list[Path]:
    found: list[Path] = []
    for folder in cfg["paths"]["sources"]:
        if folder.is_dir():
            found += [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    return sorted(found, key=lambda p: p.stat().st_mtime)


def is_settled(path: Path) -> bool:
    return time.time() - path.stat().st_mtime > 5.0


# ------------------------------------------------------------------ speech detection

def speech_spans(x: np.ndarray, rate: int, db_thr: float, min_silence: float, pad: float,
                 min_speech: float = 0.25) -> list[list[float]]:
    win = rate // 50
    n = len(x) // win
    if n == 0:
        return []
    rms = np.sqrt((x[:n * win].reshape(n, win) ** 2).mean(axis=1))
    active = 20 * np.log10(rms + 1e-7) > db_thr
    spans: list[list[float]] = []
    start = None
    for i, on in enumerate(active):
        if on and start is None:
            start = i
        elif not on and start is not None:
            spans.append([start * 0.02, i * 0.02])
            start = None
    if start is not None:
        spans.append([start * 0.02, n * 0.02])
    merged: list[list[float]] = []
    for s, e in spans:
        if merged and s - merged[-1][1] < min_silence:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    total = n * 0.02
    out: list[list[float]] = []
    for s, e in merged:
        if e - s < min_speech:
            continue
        s, e = max(s - pad, 0.0), min(e + pad, total)
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [[round(s, 3), round(e, 3)] for s, e in out]


def keep_spans_with_words(spans: list[list[float]], words: list[dict]) -> list[list[float]]:
    if not words:
        return []
    mids = np.array([(w["start"] + w["end"]) / 2 for w in words])
    return [sp for sp in spans if np.any((mids >= sp[0] - 0.3) & (mids <= sp[1] + 0.3))]


def trim_span_tails(spans: list[list[float]], words: list[dict], pad: float = 0.2,
                    max_tail: float = 0.6) -> list[list[float]]:
    if not spans or not words:
        return []
    mids = np.array([(w["start"] + w["end"]) / 2 for w in words])
    out: list[list[float]] = []
    reach = pad + max_tail
    for s, e in spans:
        hit = np.flatnonzero((mids >= s - 0.3) & (mids <= e + 0.3))
        if not len(hit):
            continue
        w_start = float(words[int(hit[0])]["start"])
        w_end = float(words[int(hit[-1])]["end"])
        ns = max(s, w_start - reach)
        ne = min(e, w_end + reach)
        if ne > ns:
            out.append([round(ns, 3), round(ne, 3)])
    return out


def spans_from_words(words: list[dict], duration: float, min_silence: float = 0.5,
                     pad: float = 0.2, min_speech: float = 0.15) -> list[list[float]]:
    if not words:
        return []
    kept: list[tuple[float, float, float]] = []
    for w in words:
        s = max(float(w["start"]), 0.0)
        e = min(max(float(w["end"]), s + 0.05), duration if duration > 0 else float(w["end"]) + 0.05)
        conf = float(w.get("conf", 1.0))
        if conf < 0.25 and e - s < 0.25:
            continue
        kept.append((s, e, conf))
    if not kept:
        return []
    groups: list[list] = [[kept[0][0], kept[0][1], kept[0][2]]]
    for s, e, conf in kept[1:]:
        if s - groups[-1][1] < min_silence:
            groups[-1][1] = max(groups[-1][1], e)
            groups[-1][2] = max(groups[-1][2], conf)
        else:
            groups.append([s, e, conf])
    out: list[list[float]] = []
    total = duration if duration > 0 else groups[-1][1] + pad
    for s, e, max_conf in groups:
        if e - s < min_speech and max_conf < 0.5:
            continue
        ps, pe = max(s - pad, 0.0), min(e + pad, total)
        if out and ps <= out[-1][1]:
            out[-1][1] = max(out[-1][1], pe)
        else:
            out.append([ps, pe])
    return [[round(s, 3), round(e, 3)] for s, e in out]


def track_correlation(a: np.ndarray, b: np.ndarray, rate: int = 4000) -> float:
    n = min(len(a), len(b))
    win = max(rate // 50, 1)
    m = n // win
    if m < 5:
        return 0.0
    fa = a[:m * win].reshape(m, win)
    fb = b[:m * win].reshape(m, win)
    thr = 10.0 ** (-50.0 / 20.0)
    active = (np.sqrt((fa ** 2).mean(axis=1)) > thr) | (np.sqrt((fb ** 2).mean(axis=1)) > thr)
    if int(active.sum()) < 5:
        return 0.0
    va = fa[active].ravel().astype(np.float64)
    vb = fb[active].ravel().astype(np.float64)
    sa, sb = va.std(), vb.std()
    if sa < 1e-8 or sb < 1e-8:
        return 0.0
    r = float(np.mean((va - va.mean()) * (vb - vb.mean())) / (sa * sb))
    return round(min(max(abs(r), 0.0), 1.0), 3)


def classify_audio(path: Path, info: dict, mic_pcm: np.ndarray, cfg: dict) -> tuple[str, float]:
    if info["n_audio"] == 0:
        return "silent", 0.0
    if info["n_audio"] == 1:
        return "mixed", 0.0
    mic = cfg["audio"]["mic_stream"]
    game = 1 - mic
    try:
        game_4k = ff.pcm(path, game, rate=4000)
        corr = track_correlation(mic_pcm[::4], game_4k, rate=4000)
    except Exception:
        return "separate", 0.0
    thr = float(cfg["audio"].get("bleed_corr", 0.45))
    return ("bleed" if corr >= thr else "separate"), corr


# ------------------------------------------------------------------ transcript

def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9']", "", word.lower())


def clean_words(words: list[dict], eps: float = 0.02, min_run: int = 3) -> list[dict]:
    out: list[dict] = []
    i, n = 0, len(words)
    while i < n:
        j = i
        while j < n and words[j]["end"] - words[j]["start"] < eps:
            j += 1
        if j - i >= min_run:
            for k in range(min(8, len(out), n - j), 0, -1):
                if [_norm(w["word"]) for w in out[-k:]] == [_norm(w["word"]) for w in words[j:j + k]]:
                    del out[-k:]
                    break
            i = j
            continue
        step = max(j, i + 1)
        out.extend(words[i:step])
        i = step
    return out


def split_sentences(words: list[dict], gap: float = 0.9, max_words: int = 45) -> list[dict]:
    groups: list[list[int]] = []
    cur: list[int] = []
    for i, w in enumerate(words):
        if cur:
            prev = words[cur[-1]]
            if (w["start"] - prev["end"] >= gap or re.search(r"[.?!]$", prev["word"])
                    or len(cur) >= max_words):
                groups.append(cur)
                cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    return [{"id": f"S{n:03d}", "i0": g[0], "i1": g[-1],
             "start": words[g[0]]["start"], "end": words[g[-1]]["end"],
             "text": " ".join(words[i]["word"] for i in g)}
            for n, g in enumerate(groups, 1)]


_model = None


def _cuda_dll_dirs() -> None:
    if os.name != "nt":
        return
    for sp in list(site.getsitepackages()) + [site.getusersitepackages()]:
        for sub in ("cublas", "cudnn"):
            d = Path(sp) / "nvidia" / sub / "bin"
            if d.is_dir():
                os.add_dll_directory(str(d))
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")


def _whisper(model_name: str):
    global _model
    if _model is None:
        _cuda_dll_dirs()
        from faster_whisper import WhisperModel
        try:
            _model = WhisperModel(model_name, device="cuda", compute_type="float16")
        except Exception as exc:
            print(f"  [transcribe] GPU load failed ({exc.__class__.__name__}), using CPU")
            _model = WhisperModel(model_name, device="cpu", compute_type="int8")
    return _model


def transcribe(x16k: np.ndarray, model_name: str) -> list[dict]:
    segments, _info = _whisper(model_name).transcribe(x16k, language="en", vad_filter=True,
                                                     word_timestamps=True)
    words: list[dict] = []
    for seg in segments:
        for w in seg.words or []:
            text = w.word.strip()
            if text:
                words.append({"start": round(w.start, 3), "end": round(w.end, 3),
                              "word": text, "conf": round(w.probability, 3)})
    return clean_words(words)


# ------------------------------------------------------------------ ingest

def load(folder: Path, name: str):
    path = folder / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save(folder: Path, name: str, data) -> None:
    (folder / name).write_text(json.dumps(data, indent=1), encoding="utf-8")


def ingest(path: Path, cfg: dict, force: bool = False) -> dict:
    rid = rec_id(path)
    folder = cfg["paths"]["library"] / rid
    stat = path.stat()
    meta = load(folder, "meta.json") if folder.exists() else None
    if (meta and not force and meta.get("version") == VERSION
            and meta.get("size") == stat.st_size and meta.get("mtime") == int(stat.st_mtime)):
        return meta
    folder.mkdir(parents=True, exist_ok=True)
    info = ff.probe(path)
    clip_max = float(cfg.get("clips", {}).get("max_seconds", 90))
    is_clip = 0 < info["duration"] <= clip_max
    mic = cfg["audio"]["mic_stream"] if info["n_audio"] >= 2 else 0
    words: list[dict] = []
    spans: list[list[float]] = []
    audio_mode = "silent"
    track_corr = 0.0
    if info["n_audio"] >= 1:
        x = ff.pcm(path, mic)
        audio_mode, track_corr = classify_audio(path, info, x, cfg)
        if audio_mode == "separate":
            raw = speech_spans(x, 16000, cfg["audio"]["vad_db"], cfg["audio"]["min_silence"],
                               cfg["audio"]["pad"])
            min_s = 1.0 if is_clip else 5.0
            if sum(e - s for s, e in raw) >= min_s:
                words = transcribe(x, cfg["transcribe"]["model"])
                spans = trim_span_tails(keep_spans_with_words(raw, words), words, cfg["audio"]["pad"])
        else:
            if len(x) and float(np.sqrt(np.mean(x ** 2))) > 1e-4:
                words = transcribe(x, cfg["transcribe"]["model"])
                spans = spans_from_words(words, info["duration"], cfg["audio"]["min_silence"],
                                         cfg["audio"]["pad"])
        del x
    sentences = split_sentences(words)
    speech = sum(e - s for s, e in spans)
    ff.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{info['duration'] * 0.4:.2f}", "-i", path,
            "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "3", folder / "thumb.jpg"], check=False)
    meta = {
        "version": VERSION, "id": rid, "source": str(path), "name": path.name,
        "size": stat.st_size, "mtime": int(stat.st_mtime),
        "start": start_time(path, info["duration"]).isoformat(timespec="seconds"),
        **info, "mic_stream": mic, "audio_mode": audio_mode, "track_corr": track_corr,
        "is_clip": is_clip,
        "speech_s": round(speech, 1),
        "talk_ratio": round(speech / info["duration"], 3) if info["duration"] else 0.0,
        "n_words": len(words), "n_sentences": len(sentences),
        "narrated": bool(speech >= 30 and len(words) >= 60),
        "summary": (meta or {}).get("summary", ""),
    }
    save(folder, "words.json", words)
    save(folder, "sentences.json", sentences)
    save(folder, "spans.json", spans)
    save(folder, "meta.json", meta)
    return meta
