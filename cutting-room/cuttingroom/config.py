"""Settings: built-in defaults <- config.toml <- user_settings.json (edited from the web UI)."""
from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict = {
    "paths": {"sources": [], "library": "library", "outbox": "outbox", "coach": "coach"},
    "channel": {
        "name": "My Channel",
        "niche": "gaming & Twitch streams",
        "tone": "energetic",          # "energetic" (punchy streamer) | "chill" | "factual"
        "links": [],                  # e.g. ["Twitch: https://twitch.tv/you", "Discord: https://discord.gg/..."]
    },
    "audio": {"mic_stream": 1, "vad_db": -45.0, "min_silence": 0.5, "pad": 0.2, "bleed_corr": 0.45},
    "tighten": {"keep_gap": 0.8, "speedup_gap": 4.0, "speedup_target": 2.5,
                "speedup_max": 8.0, "speedup_max_out": 6.0},
    "transcribe": {"model": "distil-large-v3"},
    "llm": {
        "provider": "gemini_sdk",     # "gemini_sdk" (Python google-genai) | "gemini_cli" | "cli"
        "model": "gemini-4-hydrogen",
        "deep_model": "gemini-4-neon",
        "image_model": "gemini-nano-banana-3",
        "gemini_bin": "gemini-api",
        "api_key_file": "secrets/gemini_key.txt",
        "timeout": 900,
        "cmd": ["claude", "-p"],
        "read_flag": ["--allowedTools", "Read"],
    },
    "render": {
        "game_audio": "smooth", "game_xfade": 0.5, "voice_dynamics": "broadcast",
        "fps": 60, "cq": 18, "finish_cq": 21, "workers": 3, "voice_lufs": -16.0,
        "game_under_voice": 14.0, "lufs": -14.0, "true_peak": -1.5,
    },
    "clips": {
        "max_seconds": 90,            # files up to this length are treated as Twitch Clips / quick Shorts
        "compilation_min": 3,         # minimum clips to build a Weekly Clip Compilation
        "compilation_days": 7,
    },
    "shorts": {
        "max_seconds": 45,
        "prefill": 5,                 # high-volume default: pre-mark top 5 Short candidates per VOD
        "framing": "split_cam",       # "split_cam" | "smart" | "zoom" | "fill" | "letterbox"
        "facecam_corner": "bottom_left",  # "bottom_left" | "bottom_right" | "top_left" | "top_right" | "none"
        "facecam_w": 0.24,            # fraction of 16:9 width occupied by webcam box
        "facecam_h": 0.30,            # fraction of 16:9 height occupied by webcam box
        "facecam_split": 0.34,        # top fraction of 9:16 frame dedicated to facecam
    },
    "highlights": {"target_minutes": 10},
    "auto": {"archive_min_minutes": 8, "polish_copy": True, "make_thumbnails": True},
    "thumbnails": {"auto": True, "ai_enhance": False, "style": "brass"},
    "stumbles": {"auto": True, "apply": True, "archive": True, "max_words": 12},
    "feedback": {
        "auto": False, "frames": True, "frames_per_beat": 12, "fast_wpm": 195, "slow_wpm": 115,
        "lead_in": 8.0, "silence": 8.0, "fillers_per_minute": 4.0, "restarts_per_minute": 3.0,
        "long_sentence_words": 40,
    },
    "voice": {"device": "", "archive": False, "model_align": True, "slowest": 0.5, "fastest": 2.0},
    "copy": {"title_font": "Arial Black", "title_font_file": ""},
    "youtube": {
        "client_secret": "secrets/client_secret.json", "token": "secrets/youtube_token.json",
        "privacy": "private", "category": "20", "language": "en",
        "tags": ["gaming", "twitch", "highlights", "shorts"],
        "made_for_kids": False, "altered_content": False, "captions": True, "playlists": {},
        "chunk_mb": 16, "api": "https://www.googleapis.com",
    },
}


def user_settings_path(root: Path = ROOT) -> Path:
    return root / "user_settings.json"


def _deep_copy(d: dict) -> dict:
    return {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in d.items()}


def load(path: Path | None = None) -> dict:
    cfg = {k: _deep_copy(v) for k, v in DEFAULTS.items()}
    toml_path = path or Path(os.environ.get("CR_CONFIG") or ROOT / "config.toml")
    if toml_path.exists():
        with open(toml_path, "rb") as f:
            for section, values in tomllib.load(f).items():
                if isinstance(values, dict):
                    cfg.setdefault(section, {}).update(values)
    # Browser UI settings live in user_settings.json (gitignored, survives git pull)
    if path is None:
        up = user_settings_path(ROOT)
        if up.exists():
            try:
                saved = json.loads(up.read_text(encoding="utf-8"))
                for section, values in saved.items():
                    if isinstance(values, dict):
                        cfg.setdefault(section, {}).update(values)
            except (OSError, ValueError):
                pass
    for key in ("library", "outbox", "coach"):
        p = Path(cfg["paths"][key])
        cfg["paths"][key] = p if p.is_absolute() else ROOT / p
    cfg["paths"]["sources"] = [Path(s) for s in cfg["paths"]["sources"] if str(s).strip()]
    return cfg


def save_user_settings(patch: dict, root: Path = ROOT) -> dict:
    """Persist settings edited in the web UI to user_settings.json (merged cleanly)."""
    up = user_settings_path(root)
    cur: dict = {}
    if up.exists():
        try:
            cur = json.loads(up.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cur = {}
    for section, values in patch.items():
        if isinstance(values, dict):
            cur.setdefault(section, {}).update(values)
    tmp = up.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
    tmp.replace(up)
    return load()
