"""Thin ffmpeg / ffprobe helpers. Argument lists only, never a shell."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import numpy as np


class FFError(RuntimeError):
    pass


def run(cmd: list, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        shown = " ".join(str(c) for c in cmd)
        raise FFError(f"command failed ({proc.returncode}): {shown[:700]}\n{proc.stderr[-1500:]}")
    return proc


def _rate(text: str) -> float:
    num, _, den = (text or "0/1").partition("/")
    try:
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe(path: Path) -> dict:
    info = json.loads(run(["ffprobe", "-v", "error", "-print_format", "json",
                           "-show_streams", "-show_format", path]).stdout)
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    n_audio = sum(1 for s in info.get("streams", []) if s.get("codec_type") == "audio")
    fps, vfr = 0.0, False
    if video:
        nominal, average = _rate(video.get("r_frame_rate")), _rate(video.get("avg_frame_rate"))
        # Game Bar captures report a nominal 240 with an average of 20-30: variable frame rate.
        vfr = bool(nominal and average and abs(nominal - average) > 1.0)
        fps = average if vfr else (nominal or average)
    return {
        "duration": float(info.get("format", {}).get("duration", 0.0)),
        "fps": round(fps, 3), "vfr": vfr,
        "width": int(video.get("width", 0)) if video else 0,
        "height": int(video.get("height", 0)) if video else 0,
        "n_audio": n_audio,
    }


def pcm(path: Path, stream: int, rate: int = 16000) -> np.ndarray:
    """Decode one audio stream to mono float32."""
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:a:{stream}",
                           "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"], capture_output=True)
    if proc.returncode != 0:
        raise FFError(proc.stderr.decode(errors="replace")[-800:])
    return np.frombuffer(proc.stdout, dtype=np.float32)


def pcm_stereo(path: Path, stream: int, start: float, length: float, rate: int = 48000) -> np.ndarray:
    """Decode a stretch of one audio stream to stereo int16, shape (samples, 2)."""
    proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(start, 0):.4f}", "-t", f"{length:.4f}",
                           "-i", str(path), "-map", f"0:a:{stream}", "-ac", "2", "-ar", str(rate),
                           "-f", "s16le", "-"], capture_output=True)
    if proc.returncode != 0:
        raise FFError(proc.stderr.decode(errors="replace")[-800:])
    data = np.frombuffer(proc.stdout, dtype=np.int16)
    return data[:len(data) // 2 * 2].reshape(-1, 2)


def loudness(path: Path, stream: int) -> float | None:
    """Integrated loudness (LUFS) of one audio stream. Gated, so silence does not drag it down."""
    proc = run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", f"0:a:{stream}",
                "-af", "ebur128=framelog=verbose", "-f", "null", "-"])
    found = re.findall(r"I:\s*(-?[\d.]+) LUFS", proc.stderr)
    value = float(found[-1]) if found else None
    return None if value is None or value < -69 else value


_ENCODER: list[str] | None = None


def nvenc_available() -> bool:
    global _ENCODER
    if _ENCODER is None:
        ok = run(["ffmpeg", "-v", "quiet", "-f", "lavfi", "-i", "nullsrc=s=256x256:d=0.1",
                  "-c:v", "h264_nvenc", "-f", "null", "-"], check=False).returncode == 0
        _ENCODER = ["nvenc"] if ok else ["x264"]
    return _ENCODER == ["nvenc"]


def video_encoder(cq: int) -> list[str]:
    """Quality-targeted H.264. NVENC when the GPU has it, x264 otherwise."""
    if nvenc_available():
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                "-g", "120", "-bf", "0", "-pix_fmt", "yuv420p"]
    # No B-frames: every segment then starts at timestamp zero, which keeps the join exact.
    return ["-c:v", "libx264", "-preset", "fast", "-crf", str(cq), "-g", "120", "-bf", "0",
            "-pix_fmt", "yuv420p"]


def encoder_name() -> str:
    return "h264_nvenc" if nvenc_available() else "libx264"
