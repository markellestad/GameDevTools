"""Unified LLM & multimodal backend: pure Python `google-genai` SDK (default) + optional CLI fallbacks.

Default provider is `"gemini_sdk"` using `from google import genai` (google-genai >= 3.8.0) and the
Interactions API (`client.interactions.create`), so users only need to paste a single Gemini API key
in the browser Settings page (saved to `secrets/gemini_key.txt`) or set `GEMINI_API_KEY`.

Also supports:
- `provider = "gemini_cli"` (if the user prefers the standalone `gemini-api` CLI)
- `provider = "cli"` (any stdin/stdout CLI such as `claude -p`)
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import subprocess
import time
from pathlib import Path

from . import ff
from .config import ROOT

INLINE_LIMIT_BYTES = 13 * 1024 * 1024   # send small files inline, larger via Gemini Files API
FILE_TTL_SECONDS = 44 * 3600            # Files API TTL is 48h; refresh after 44h


def provider(cfg: dict) -> str:
    """'gemini_sdk' (default) | 'gemini_cli' | 'cli'."""
    llm = cfg.get("llm", {})
    if "provider" in llm:
        p = str(llm["provider"]).lower()
        return "gemini_cli" if p == "gemini" else p
    return "cli" if llm.get("cmd") and not llm.get("model") else "gemini_sdk"


def is_gemini(cfg: dict) -> bool:
    return provider(cfg) in ("gemini_sdk", "gemini_cli")


def active_model(cfg: dict, model: str = "") -> str:
    llm = cfg.get("llm", {})
    if model:
        return model
    if is_gemini(cfg):
        return str(llm.get("model") or "gemini-4-hydrogen")
    cmd = [str(c) for c in llm.get("cmd", [])]
    return cmd[cmd.index("--model") + 1] if "--model" in cmd[:-1] else (cmd[0] if cmd else "")


def display_name(model_id: str) -> str:
    m = (model_id or "").strip()
    if not m:
        return "AI"
    known = {
        "gemini-4-hydrogen": "Gemini Hydrogen",
        "gemini-4-neon": "Gemini Neon",
        "gemini-4-carbon": "Gemini Carbon",
        "gemini-3.5-flash-lite": "Gemini Flash Lite",
        "gemini-nano-banana-3": "Nano Banana 3",
        "gemini-nano-banana-2.1": "Nano Banana 2.1",
    }
    if m in known:
        return known[m]
    if m.startswith("claude-"):
        return "Claude " + " ".join(p.capitalize() for p in m.split("-")[1:])
    return m


# ------------------------------------------------------------------ API key management

def api_key_path(cfg: dict) -> Path:
    p = Path(cfg.get("llm", {}).get("api_key_file") or "secrets/gemini_key.txt")
    return p if p.is_absolute() else ROOT / p


def get_api_key(cfg: dict) -> str:
    """Resolve Gemini API key: secrets/gemini_key.txt first, then GEMINI_API_KEY env var."""
    p = api_key_path(cfg)
    if p.exists():
        val = p.read_text(encoding="utf-8").strip()
        if val:
            return val
    return os.environ.get("GEMINI_API_KEY", "").strip()


def save_api_key(cfg: dict, key: str) -> dict:
    clean = key.strip()
    p = api_key_path(cfg)
    if not clean:
        p.unlink(missing_ok=True)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(clean + "\n", encoding="utf-8")
    return key_status(cfg)


def key_status(cfg: dict) -> dict:
    k = get_api_key(cfg)
    if not k:
        return {"configured": False, "masked": "", "source": ""}
    src = "file" if api_key_path(cfg).exists() and api_key_path(cfg).read_text(encoding="utf-8").strip() else "env"
    masked = f"{k[:4]}...{k[-4:]}" if len(k) > 10 else "****"
    return {"configured": True, "masked": masked, "source": src}


# ------------------------------------------------------------------ SDK client & Files API

def _sdk_client(cfg: dict, api_version: str | None = None, timeout_ms: int | None = None):
    try:
        from google import genai
    except ImportError as exc:
        raise ValueError("google-genai is not installed. Run setup.cmd or `pip install -U google-genai`.") from exc
    key = get_api_key(cfg)
    if not key:
        raise ValueError("No Gemini API key set. Open Settings in Cutting Room and paste your key from aistudio.google.com/apikey.")
    opts: dict = {}
    if api_version:
        opts["api_version"] = api_version
    if timeout_ms:
        opts["timeout"] = timeout_ms
    return genai.Client(api_key=key, http_options=opts) if opts else genai.Client(api_key=key)


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    known = {".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
             ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
             ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4"}
    return known.get(ext) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _content_type(mime: str) -> str:
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("image/"):
        return "image"
    return "document"


def _upload_sdk(path: Path, cfg: dict, cache_dir: Path | None = None, log=print) -> tuple[str, str]:
    path = Path(path)
    st = path.stat()
    mime = _guess_mime(path)
    cache_file = (cache_dir or path.parent) / "gemini_files_sdk.json"
    cache: dict = {}
    if cache_file.exists():
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
    hit = cache.get(path.name)
    now = time.time()
    if (hit and hit.get("size") == st.st_size and hit.get("mtime") == int(st.st_mtime)
            and now - float(hit.get("uploaded", 0)) < FILE_TTL_SECONDS and hit.get("uri")):
        return str(hit["uri"]), str(hit.get("mime") or mime)
    log(f"  [gemini] uploading {path.name} ({st.st_size / 1e6:.1f} MB)...")
    client = _sdk_client(cfg)
    fobj = client.files.upload(file=str(path))
    deadline = time.time() + 300
    while getattr(getattr(fobj, "state", None), "name", "ACTIVE") == "PROCESSING":
        if time.time() > deadline:
            raise ValueError(f"timed out waiting for Gemini to process {path.name}")
        time.sleep(2.5)
        fobj = client.files.get(name=fobj.name)
    state = getattr(getattr(fobj, "state", None), "name", "ACTIVE")
    if state == "FAILED":
        raise ValueError(f"Gemini Files API failed to process {path.name}")
    uri = str(getattr(fobj, "uri", None) or fobj.name)
    mime_out = str(getattr(fobj, "mime_type", None) or mime)
    cache[path.name] = {"uri": uri, "mime": mime_out, "size": st.st_size, "mtime": int(st.st_mtime), "uploaded": now}
    try:
        cache_file.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    except OSError:
        pass
    return uri, mime_out


def _build_sdk_inputs(prompt: str, inputs: list[str | Path] | None, cfg: dict,
                      cache_dir: Path | None, log) -> str | list[dict]:
    if not inputs:
        return prompt
    blocks: list[dict] = []
    for item in inputs:
        p = Path(item)
        if not p.exists():
            continue
        mime = _guess_mime(p)
        ctype = _content_type(mime)
        if p.stat().st_size > INLINE_LIMIT_BYTES or ctype == "video":
            uri, umime = _upload_sdk(p, cfg, cache_dir=cache_dir, log=log)
            blocks.append({"type": _content_type(umime), "uri": uri, "mime_type": umime})
        else:
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            blocks.append({"type": ctype, "data": b64, "mime_type": mime})
    blocks.append({"type": "text", "text": prompt})
    return blocks


# ------------------------------------------------------------------ CLI fallbacks

def cli_cmd(cfg: dict, model: str = "", read: bool = False) -> list[str]:
    cmd = [str(c) for c in cfg["llm"]["cmd"]]
    if model:
        if "--model" in cmd[:-1]:
            cmd[cmd.index("--model") + 1] = model
        else:
            cmd += ["--model", model]
    if read:
        cmd += [str(c) for c in cfg["llm"].get("read_flag", [])]
    return cmd


def extract_gemini_text(raw_json: str) -> str:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"gemini-api returned non-JSON envelope: {raw_json[:200]}") from exc
    status = str(data.get("status", "")).lower()
    if status and status not in ("completed", "ok"):
        raise ValueError(f"gemini-api interaction status={status}")
    parts: list[str] = []
    for step in data.get("steps") or []:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        for item in step.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                parts.append(str(item["text"]))
    text = "".join(parts).strip()
    if not text:
        raise ValueError("gemini-api returned no model_output text")
    return text


def _upload_cli(path: Path, cfg: dict, cache_dir: Path | None = None, log=print) -> str:
    path = Path(path)
    st = path.stat()
    cache_file = (cache_dir or path.parent) / "gemini_files.json"
    cache = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    hit = cache.get(path.name)
    now = time.time()
    if (hit and hit.get("size") == st.st_size and hit.get("mtime") == int(st.st_mtime)
            and now - float(hit.get("uploaded", 0)) < FILE_TTL_SECONDS and str(hit.get("uri", "")).startswith("files/")):
        return str(hit["uri"])
    log(f"  [gemini] uploading {path.name} ({st.st_size / 1e6:.1f} MB)...")
    gbin = str(cfg.get("llm", {}).get("gemini_bin") or "gemini-api")
    proc = subprocess.run([gbin, "files", "upload", str(path), "--wait", "--display-name", path.name],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if proc.returncode != 0:
        raise ValueError(f"gemini-api upload failed: {proc.stderr[-300:]}")
    uri = next((ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("files/")), "")
    if not uri:
        raise ValueError(f"unexpected upload output: {proc.stdout[:200]}")
    cache[path.name] = {"uri": uri, "size": st.st_size, "mtime": int(st.st_mtime), "uploaded": now}
    cache_file.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    return uri


# ------------------------------------------------------------------ compact review clips

def make_review_clip(meta: dict, folder: Path, start: float = 0.0, end: float | None = None,
                     fps: int = 2, height: int = 360, name: str = "review.mp4", log=print) -> Path | None:
    """Create a compact low-bitrate MP4 (video + mixed audio) for Gemini to watch and listen to."""
    src = Path(meta["source"])
    if not src.exists():
        return None
    out_dir = folder / "review"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / name
    sig_file = out.with_suffix(".sig")
    dur = (end - start) if end is not None else float(meta.get("duration", 0.0))
    sig = json.dumps([meta.get("size"), meta.get("mtime"), round(start, 2), round(dur, 2), fps, height,
                      meta.get("audio_mode", "")])
    if out.exists() and sig_file.exists() and sig_file.read_text(encoding="utf-8") == sig:
        return out
    n_audio = int(meta.get("n_audio", 0))
    mode = meta.get("audio_mode", "separate" if n_audio >= 2 else "mixed")
    if n_audio >= 2 and mode == "separate":
        mic, game = int(meta.get("mic_stream", 1)), 1 - int(meta.get("mic_stream", 1))
        audio = f"[0:a:{mic}]aresample=24000[m];[0:a:{game}]aresample=24000,volume=-10dB[g];[m][g]amix=inputs=2:normalize=0:duration=longest[a]"
    elif n_audio >= 1:
        stream = int(meta.get("mic_stream", 0)) if n_audio >= 2 else 0
        audio = f"[0:a:{stream}]aresample=24000[a]"
    else:
        audio = None
    vfilt = f"[0:v]fps={fps},scale=-2:{height}[v]"
    cmd: list = ["ffmpeg", "-y", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    if end is not None and end > start:
        cmd += ["-t", f"{end - start:.3f}"]
    cmd += ["-i", str(src)]
    if audio:
        cmd += ["-filter_complex", f"{vfilt};{audio}", "-map", "[v]", "-map", "[a]",
                "-c:a", "aac", "-ac", "1", "-b:a", "48k"]
    else:
        cmd += ["-filter_complex", vfilt, "-map", "[v]", "-an"]
    tmp = out.with_suffix(".part.mp4")
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(tmp)]
    try:
        ff.run(cmd)
        tmp.replace(out)
        sig_file.write_text(sig, encoding="utf-8")
        log(f"  [review] built {out.name} ({out.stat().st_size / 1e6:.1f} MB)")
        return out
    except ff.FFError as exc:
        log(f"  [review] could not build clip {name}: {exc}")
        tmp.unlink(missing_ok=True)
        return None


# ------------------------------------------------------------------ main entry points

def run_model(cfg: dict, prompt: str, model: str = "", read: bool = False,
              inputs: list[str | Path] | None = None, json_mode: bool = True,
              schema: dict | None = None, system: str = "", cache_dir: Path | None = None,
              log=print) -> str:
    """Send a prompt (+ optional video/audio/image media) to Gemini SDK or configured CLI."""
    prov = provider(cfg)
    timeout = int(cfg.get("llm", {}).get("timeout", 900))
    if prov == "gemini_sdk":
        client = _sdk_client(cfg, timeout_ms=timeout * 1000)
        payload = _build_sdk_inputs(prompt, inputs, cfg, cache_dir, log)
        kw: dict = {"model": active_model(cfg, model), "input": payload, "store": False}
        if system:
            kw["system_instruction"] = system
        if json_mode:
            rf: dict = {"type": "text", "mime_type": "application/json"}
            if schema:
                rf["schema"] = schema
            kw["response_format"] = rf
        interaction = client.interactions.create(**kw)
        text = (getattr(interaction, "output_text", None) or "").strip()
        if not text:
            raise ValueError("Gemini returned empty output_text")
        return text

    if prov == "gemini_cli":
        gbin = str(cfg.get("llm", {}).get("gemini_bin") or "gemini-api")
        body: dict = {"store": False}
        if json_mode:
            rf = {"type": "text", "mime_type": "application/json"}
            if schema:
                rf["schema"] = schema
            body["response_format"] = rf
        cmd = [gbin, "generate", "--stdin", "--model", active_model(cfg, model),
               "--stream=false", "-o", "json", "--body", json.dumps(body)]
        if system:
            cmd += ["--system", system]
        for item in inputs or []:
            p = Path(item)
            if p.exists():
                cmd += ["-i", _upload_cli(p, cfg, cache_dir, log) if p.stat().st_size > INLINE_LIMIT_BYTES else str(p)]
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", cwd=ROOT, timeout=timeout)
        if proc.returncode != 0:
            raise ValueError(f"gemini-api exited {proc.returncode}: {proc.stderr[-400:]}")
        return extract_gemini_text(proc.stdout)

    proc = subprocess.run(cli_cmd(cfg, model, read), input=prompt, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", cwd=ROOT, timeout=timeout)
    if proc.returncode != 0:
        raise ValueError(f"model command exited {proc.returncode}: {proc.stderr[-300:]}")
    return proc.stdout


def generate_image(prompt: str, out: Path, cfg: dict, inputs: list[Path] | None = None,
                   aspect: str = "16:9", size: str = "2K", mime: str = "image/jpeg") -> Path:
    """Generate or enhance an image with Nano Banana (`gemini-nano-banana-3`)."""
    model = str(cfg.get("llm", {}).get("image_model") or "gemini-nano-banana-3")
    out.parent.mkdir(parents=True, exist_ok=True)
    if provider(cfg) == "gemini_sdk":
        client = _sdk_client(cfg, api_version="v1beta", timeout_ms=300_000)
        blocks: list[dict] = []
        for p in inputs or []:
            pp = Path(p)
            if pp.exists():
                blocks.append({"type": "image", "mime_type": _guess_mime(pp),
                               "data": base64.b64encode(pp.read_bytes()).decode("ascii")})
        blocks.append({"type": "text", "text": prompt})
        resp = client.interactions.create(
            model=model,
            input=blocks if len(blocks) > 1 else prompt,
            response_modalities=["image"],
            response_format={"type": "image", "aspect_ratio": aspect, "image_size": size, "mime_type": mime},
            store=False,
        )
        img = getattr(resp, "output_image", None)
        if not img or not getattr(img, "data", None):
            raise ValueError("Nano Banana returned no image data")
        out.write_bytes(base64.b64decode(img.data))
        return out

    gbin = str(cfg.get("llm", {}).get("gemini_bin") or "gemini-api")
    cmd = [gbin, "image", prompt, "-m", model, "--aspect-ratio", aspect,
           "--image-size", size, "--output-mime-type", mime, "--out", str(out)]
    for p in inputs or []:
        if Path(p).exists():
            cmd += ["-i", str(p)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          cwd=ROOT, timeout=300)
    if proc.returncode != 0:
        raise ValueError(f"image generation failed: {proc.stderr[-400:]}")
    return out
