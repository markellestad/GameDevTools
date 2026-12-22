"""Renderer: segments -> cached encodes -> one joined, loudness-normalised file.

Each segment is encoded once (H.264 + uncompressed audio) and cached by content key, so a
re-render after an edit only encodes what changed. The join re-encodes audio in one pass,
which avoids the clicks and drift of joining many separately encoded AAC pieces.
"""
from __future__ import annotations

import hashlib
import json
import re
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import edl, ff
from .edl import Seg

CACHE_VERSION = 5
# Segments are MOV, not MKV: Matroska stores timestamps in whole milliseconds, so 60 fps frame
# times drift off the frame grid when hundreds of segments are joined (measured 2026-11-11:
# 1,739 duplicate-timestamp warnings and 87 ms of video drift over 27 minutes).
SEG_EXT = ".mov"


def _clamp(v: float, lo: float, hi: float) -> float:
    return min(max(v, lo), hi)


def is_mixed(meta: dict) -> bool:
    """True when voice and game audio are baked into one stream (single-track VOD or OBS track bleed)."""
    return meta.get("n_audio", 0) == 1 or meta.get("audio_mode") in ("mixed", "bleed")


def voice_fx(cfg: dict, mixed: bool = False) -> str:
    """Voice dynamics chain applied after loudness gain: evens loud peaks and quiet muttering."""
    mode = cfg["render"].get("voice_dynamics", "broadcast")
    if mode == "off":
        return "highpass=f=70"
    if mixed:
        # Gentler ratio on mixed voice+music tracks so background music doesn't pump during pauses.
        return ("highpass=f=60,"
                "acompressor=threshold=-22dB:ratio=2.2:attack=15:release=250:makeup=2dB:knee=6dB,"
                "alimiter=limit=0.89:attack=5:release=50")
    if mode == "gentle":
        return ("highpass=f=75,"
                "acompressor=threshold=-22dB:ratio=2.2:attack=12:release=200:makeup=2dB:knee=6dB,"
                "alimiter=limit=0.89:attack=5:release=50")
    return ("highpass=f=80,"
            "acompressor=threshold=-24dB:ratio=3.5:attack=10:release=180:makeup=4dB:knee=6dB,"
            "alimiter=limit=0.89:attack=5:release=50")


def levels(meta: dict, cfg: dict, folder: Path) -> dict:
    """Static gains for the whole recording (measured once, cached)."""
    cache = folder / "levels.json"
    r = cfg["render"]
    mode = meta.get("audio_mode", "separate" if meta.get("n_audio", 0) >= 2 else "mixed")
    key = [meta["size"], meta["mtime"], r["voice_lufs"], r["game_under_voice"], meta["narrated"], mode]
    if cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
        if data.get("key") == key:
            return data
    src = Path(meta["source"])
    data = {"key": key, "mic_gain": 0.0, "game_gain": 0.0, "mic_lufs": None, "game_lufs": None}
    if meta["n_audio"] >= 2 and not is_mixed(meta):
        mic, game = meta["mic_stream"], 1 - meta["mic_stream"]
        data["mic_lufs"] = ff.loudness(src, mic) if meta["narrated"] else None
        data["game_lufs"] = ff.loudness(src, game)
        if data["mic_lufs"] is not None:
            data["mic_gain"] = _clamp(r["voice_lufs"] - data["mic_lufs"], -20, 30)
        if data["game_lufs"] is not None:
            target = r["voice_lufs"] - (r["game_under_voice"] if data["mic_lufs"] is not None else 0)
            data["game_gain"] = _clamp(target - data["game_lufs"], -30, 20)
    elif meta["n_audio"] >= 1:
        stream = meta.get("mic_stream", 0) if meta["n_audio"] >= 2 else 0
        data["game_lufs"] = ff.loudness(src, stream)
        if data["game_lufs"] is not None:
            data["game_gain"] = _clamp(r["voice_lufs"] - data["game_lufs"], -20, 20)
            data["mic_gain"] = data["game_gain"]
    cache.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return data


def smooth_game(meta: dict, cfg: dict) -> bool:
    """Game audio as its own crossfaded layer (game_bed) instead of being cut with the picture.

    Needs the game on its own clean track, so single-track VODs and track-bleed recordings keep
    single-stream audio without double-mixing.
    """
    return cfg["render"].get("game_audio", "smooth") == "smooth" and meta["n_audio"] >= 2 and not is_mixed(meta)


def seg_key(meta: dict, seg: Seg, lv: dict, cfg: dict) -> str:
    r = cfg["render"]
    extra: list = []   # only present for take segments, so ordinary segments keep their cache keys
    if seg.take or not (seg.fade_in and seg.fade_out):
        st = Path(seg.take).stat() if seg.take else None
        extra = [seg.fade_in, seg.fade_out, seg.take, st.st_size if st else 0, int(st.st_mtime) if st else 0,
                 round(seg.take_in, 4), seg.take_stream, round(seg.take_gain, 2), round(seg.hold, 4)]
    blob = json.dumps([CACHE_VERSION, meta["size"], meta["mtime"], round(seg.src_in, 4),
                       round(seg.src_out, 4), seg.speed, seg.voice, round(lv["mic_gain"], 2),
                       round(lv["game_gain"], 2), r["fps"], r["cq"], ff.encoder_name(),
                       r.get("voice_dynamics", "broadcast"), meta.get("audio_mode", "")] + extra
                      + (["voice-only"] if smooth_game(meta, cfg) else []))
    return hashlib.sha1(blob.encode()).hexdigest()[:20]


def atempo_chain(speed: float) -> str:
    """Chain ffmpeg `atempo` filters within [0.5, 2.0] per stage.

    Single-stage `atempo` > 2.0 can fail with ENOMEM (-12) in FFmpeg 8.1+ and degrades audio quality.
    """
    if abs(speed - 1.0) <= 1e-6 or speed <= 0:
        return ""
    stages: list[str] = []
    rem = float(speed)
    while rem > 2.0 + 1e-6:
        stages.append("atempo=2.0")
        rem /= 2.0
    while rem < 0.5 - 1e-6:
        stages.append("atempo=0.5")
        rem /= 0.5
    if abs(rem - 1.0) > 1e-6 or not stages:
        stages.append(f"atempo={rem:.6f}")
    return ",".join(stages) + ","


def seg_command(meta: dict, seg: Seg, lv: dict, cfg: dict, out: Path) -> list:
    fps = cfg["render"]["fps"]
    frames = seg.frames(fps)
    out_dur = frames / fps
    # A plain input seek is exact enough here: tests/sync_check.py measures sound against
    # picture at 0.6 ms worst case across 66 joined segments.
    video = f"[0:v]setpts=(PTS-STARTPTS)/{seg.speed:.6f},fps={fps}"
    if meta["height"] != 1080 or meta["width"] != 1920:
        video += ",scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2"
    if seg.hold > 0:
        video += f",tpad=stop_mode=clone:stop_duration={seg.hold + 0.1:.4f}"
    video += ",format=yuv420p[v]"
    fade = 0.012
    fades = (f"afade=t=in:d={fade}," if seg.fade_in else "") + \
            (f"afade=t=out:st={max(out_dur - fade, 0):.4f}:d={fade}," if seg.fade_out else "")
    tail = f"aformat=sample_fmts=fltp:channel_layouts=stereo,{fades}apad,atrim=duration={out_dur:.6f}[a]"
    tempo = atempo_chain(seg.speed)
    extra_input: list = []
    vfx = voice_fx(cfg, mixed=False)
    mfx = voice_fx(cfg, mixed=True)
    if smooth_game(meta, cfg):
        # The segment carries the voice alone. The game audio is laid under the whole cut by game_bed.
        if seg.take:
            extra_input = ["-ss", f"{seg.take_in:.4f}", "-t", f"{out_dur + 0.2:.4f}", "-i", seg.take]
            audio = f"[1:a:{seg.take_stream}]aresample=48000,volume={seg.take_gain:.2f}dB,{vfx}," + tail
        elif seg.voice and seg.speed == 1.0:
            audio = (f"[0:a:{meta['mic_stream']}]aresample=48000,"
                     f"volume={lv['mic_gain']:.2f}dB,{vfx}," + tail)
        else:
            audio = f"anullsrc=r=48000:cl=stereo,atrim=duration={out_dur:.6f}[a]"
    elif seg.take:
        # Re-recorded narration: the take is a second input, the original mic is not used at all.
        if meta["n_audio"] < 2 or is_mixed(meta):
            reason = ("has track bleed between mic and game" if meta.get("audio_mode") == "bleed"
                      else "has one mixed track")
            raise ff.FFError(f"a take needs separate game and mic tracks; "
                             f"{meta['name']} {reason}, so the old voice cannot be removed")
        game = 1 - meta["mic_stream"]
        extra_input = ["-ss", f"{seg.take_in:.4f}", "-t", f"{out_dur + 0.2:.4f}", "-i", seg.take]
        audio = (f"[1:a:{seg.take_stream}]aresample=48000,volume={seg.take_gain:.2f}dB,{vfx}[m];"
                 f"[0:a:{game}]aresample=48000,{tempo}volume={lv['game_gain']:.2f}dB,apad[g];"
                 f"[m][g]amix=inputs=2:normalize=0:duration=first," + tail)
    elif meta["n_audio"] >= 2 and not is_mixed(meta):
        mic, game = meta["mic_stream"], 1 - meta["mic_stream"]
        if seg.voice and seg.speed == 1.0:
            audio = (f"[0:a:{mic}]aresample=48000,volume={lv['mic_gain']:.2f}dB,{vfx}[m];"
                     f"[0:a:{game}]aresample=48000,volume={lv['game_gain']:.2f}dB[g];"
                     f"[m][g]amix=inputs=2:normalize=0:duration=longest," + tail)
        else:
            audio = f"[0:a:{game}]aresample=48000,{tempo}volume={lv['game_gain'] - 3:.2f}dB," + tail
    elif meta["n_audio"] >= 1:
        stream = meta.get("mic_stream", 0) if meta["n_audio"] >= 2 else 0
        if seg.voice and seg.speed == 1.0:
            audio = f"[0:a:{stream}]aresample=48000,volume={lv['game_gain']:.2f}dB,{mfx}," + tail
        else:
            audio = f"[0:a:{stream}]aresample=48000,{tempo}volume={lv['game_gain'] - 3:.2f}dB," + tail
    else:
        audio = f"anullsrc=r=48000:cl=stereo,atrim=duration={out_dur:.6f}[a]"
    return ["ffmpeg", "-y", "-v", "error", "-ss", f"{seg.src_in:.4f}",
            "-t", f"{seg.src_out - seg.src_in:.4f}", "-i", meta["source"], *extra_input,
            "-filter_complex", video + ";" + audio, "-map", "[v]", "-map", "[a]",
            "-frames:v", str(frames), *ff.video_encoder(cfg["render"]["cq"]),
            "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", out]


def render_segments(meta: dict, segs: list[Seg], cfg: dict, folder: Path, log=print) -> list[Path]:
    """Encode what is missing from the cache; return segment files in output order."""
    cache = folder / "segments"
    cache.mkdir(exist_ok=True)
    lv = levels(meta, cfg, folder)
    ff.nvenc_available()  # probe once, before the worker threads start
    paths = [cache / f"{seg_key(meta, s, lv, cfg)}{SEG_EXT}" for s in segs]
    todo = {p: s for p, s in zip(paths, segs) if not p.exists()}

    def encode(item) -> None:
        path, seg = item
        tmp = path.with_suffix(".part" + SEG_EXT)
        ff.run(seg_command(meta, seg, lv, cfg, tmp))
        tmp.replace(path)

    if todo:
        with ThreadPoolExecutor(max_workers=cfg["render"]["workers"]) as pool:
            list(pool.map(encode, todo.items()))
    log(f"  [render] {len(segs)} segments: {len(todo)} encoded, {len(segs) - len(todo)} from cache")
    return paths


RATE = 48000


def game_bed(meta: dict, segs: list[Seg], cfg: dict, folder: Path, workdir: Path, log=print) -> Path | None:
    """The game audio for a whole cut, as one WAV: normal speed throughout, crossfaded at every jump.

    None when the recording has no separate game track or `game_audio = "cut"`.
    """
    if not smooth_game(meta, cfg):
        return None
    r = cfg["render"]
    runs = edl.bed_runs(segs, r["fps"], r.get("game_xfade", 0.5), meta["duration"])
    total = int(round(edl.total(segs, r["fps"]) * RATE))
    gain = 10 ** (levels(meta, cfg, folder)["game_gain"] / 20)
    game = 1 - meta["mic_stream"]

    def piece(run: dict) -> np.ndarray:
        n = int(round(run["len"] * RATE))
        a = ff.pcm_stereo(Path(meta["source"]), game, run["src"], run["len"] + 0.05, RATE)[:n].astype(np.float32)
        if len(a) < n:                                        # ran off the end of the recording
            a = np.vstack([a, np.zeros((n - len(a), 2), np.float32)])
        env = np.full(n, gain, np.float32)
        fi, fo = (min(int(round(run[k] * RATE)), n) for k in ("fade_in", "fade_out"))
        if fi:
            env[:fi] *= np.sin(np.linspace(0, np.pi / 2, fi, dtype=np.float32))   # equal power: sin in, cos out
        if fo:
            env[n - fo:] *= np.cos(np.linspace(0, np.pi / 2, fo, dtype=np.float32))
        return a * env[:, None]

    out = np.zeros((total, 2), np.int16)
    with ThreadPoolExecutor(max_workers=r["workers"]) as pool:
        for k in range(0, len(runs), 12):                      # a few at a time: a long cut has hundreds
            batch = runs[k:k + 12]
            for run, a in zip(batch, pool.map(piece, batch)):
                i0 = int(round(run["out"] * RATE))
                a = a[max(-i0, 0):]
                i0 = max(i0, 0)
                i1 = min(i0 + len(a), total)
                if i1 > i0:
                    out[i0:i1] = np.clip(out[i0:i1] + a[:i1 - i0], -32768, 32767).astype(np.int16)
    edge = min(int(0.012 * RATE), total // 2)                  # no click at the very start and end
    if edge:
        ramp = np.linspace(0, 1, edge, dtype=np.float32)[:, None]
        out[:edge] = (out[:edge] * ramp).astype(np.int16)
        out[total - edge:] = (out[total - edge:] * ramp[::-1]).astype(np.int16)
    workdir.mkdir(parents=True, exist_ok=True)
    path = workdir / "game_bed.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(out.tobytes())
    log(f"  [render] game audio: {len(runs)} stretches at normal speed, crossfaded over {r.get('game_xfade', 0.5):g} s")
    return path


def _mix(bed: Path | None) -> str:
    """The audio graph up to the point where loudness is set: the segments' audio, plus the game bed."""
    return "[0:a][1:a]amix=inputs=2:normalize=0:duration=first" if bed else "[0:a]anull"


def _loudnorm_measure(list_file: Path, cfg: dict, bed: Path | None = None) -> dict | None:
    r = cfg["render"]
    proc = ff.run(["ffmpeg", "-hide_banner", "-nostats", "-f", "concat", "-safe", "0", "-i", list_file,
                   *(["-i", bed] if bed else []), "-filter_complex",
                   f"{_mix(bed)},loudnorm=I={r['lufs']}:TP={r['true_peak']}:LRA=11:print_format=json[a]",
                   "-map", "[a]", "-f", "null", "-"])
    found = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr, flags=re.S)
    if not found:
        return None
    data = json.loads(found[-1])
    return None if "inf" in str(data.get("input_i", "")) else data


def join(paths: list[Path], out: Path, cfg: dict, workdir: Path, vfilter: str | None = None,
         bed: Path | None = None) -> None:
    """Concatenate cached segments into the final file, normalising loudness.

    Without vfilter the video is copied as-is. With one (vertical layout, burned text) the
    video is encoded a second time; ffmpeg runs in workdir so filters can name files there.
    """
    r = cfg["render"]
    workdir.mkdir(parents=True, exist_ok=True)
    list_file = workdir / "concat.txt"
    list_file.write_text("".join(f"file '{p.as_posix()}'\n" for p in paths), encoding="utf-8")
    cmd: list = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_file,
                 *(["-i", bed] if bed else [])]
    audio = _mix(bed)
    m = _loudnorm_measure(list_file, cfg, bed)
    if m:
        lra = _clamp(float(m["input_lra"]) + 1.0, 11.0, 30.0)  # keeps loudnorm in linear mode
        audio += (f",loudnorm=I={r['lufs']}:TP={r['true_peak']}:LRA={lra:.1f}:"
                  f"measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
                  f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
                  f"offset={m['target_offset']}:linear=true")
    if vfilter:
        cmd += ["-filter_complex", f"[0:v]{vfilter}[v];{audio}[a]", "-map", "[v]", *ff.video_encoder(r["finish_cq"])]
    else:
        cmd += ["-filter_complex", f"{audio}[a]", "-map", "0:v", "-c:v", "copy"]
    cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", out]
    ff.run(cmd, cwd=workdir)


def check(path: Path) -> dict:
    """Measured facts about a finished file, for the render report."""
    info = ff.probe(path)
    decode = ff.run(["ffmpeg", "-v", "error", "-i", path, "-f", "null", "-"], check=False)
    streams = json.loads(ff.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration",
                                 "-of", "json", path]).stdout)["streams"]
    durs = {s["codec_type"]: float(s.get("duration", 0) or 0) for s in streams}
    return {"seconds": round(info["duration"], 2), "fps": info["fps"],
            "size": f"{info['width']}x{info['height']}", "lufs": ff.loudness(path, 0),
            # Audio normally runs a few tens of ms past the last frame (AAC frame padding).
            # This is a tail length, not a sync measurement: tests/sync_check.py measures sync.
            "audio_tail_ms": round((durs.get("audio", 0) - durs.get("video", 0)) * 1000),
            "decode_errors": len([ln for ln in decode.stderr.splitlines() if ln.strip()])}
