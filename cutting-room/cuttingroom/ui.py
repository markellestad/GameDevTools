"""The local web app: a small server on 127.0.0.1 that the browser talks to.

Standard library only. Runs pipeline commands as background jobs, serves video previews with
HTTP byte ranges, and includes a zero-TOML Browser Settings & First-Run Setup Wizard.
"""
from __future__ import annotations

import json
import mimetypes
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import beats as beats_mod
from . import build, coach, config, edl, feedback, ff, ingest, llm, publish, render, youtube
from . import stumbles as stumbles_mod
from .config import ROOT

PORT = 8765
PAGE = Path(__file__).resolve().parent / "ui.html"

# ------------------------------------------------------------------ jobs

JOBS: list[dict] = []
_lock = threading.Lock()
_wake = threading.Event()


def submit(args: list[str], label: str) -> dict:
    with _lock:
        for j in JOBS:
            if j["args"] == args and j["status"] in ("queued", "running"):
                return j
        job = {"id": len(JOBS) + 1, "label": label, "args": args, "status": "queued", "log": [],
               "started": None, "ended": None}
        JOBS.append(job)
    _wake.set()
    return job


def _worker() -> None:
    while True:
        _wake.wait()
        with _lock:
            job = next((j for j in JOBS if j["status"] == "queued"), None)
            if job is None:
                _wake.clear()
                continue
            job["status"], job["started"] = "running", time.time()
        try:
            proc = subprocess.Popen([sys.executable, "-u", str(ROOT / "cr.py"), *job["args"]], cwd=ROOT,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace")
            for line in proc.stdout:
                job["log"].append(line.rstrip("\n"))
            job["status"] = "done" if proc.wait() == 0 else "failed"
        except OSError as exc:
            job["log"].append(str(exc))
            job["status"] = "failed"
        job["ended"] = time.time()


def jobs_view() -> list[dict]:
    with _lock:
        return [{"id": j["id"], "label": j["label"], "status": j["status"], "log": j["log"][-60:],
                 "seconds": round((j["ended"] or time.time()) - j["started"]) if j["started"] else 0}
                for j in JOBS[-12:]]


# ------------------------------------------------------------------ settings & setup wizard

def _needs_setup(cfg: dict) -> bool:
    no_sources = not cfg["paths"]["sources"]
    no_key = llm.provider(cfg) == "gemini_sdk" and not llm.get_api_key(cfg)
    return no_sources or no_key


def settings_view(cfg: dict) -> dict:
    return {
        "needs_setup": _needs_setup(cfg),
        "gemini_key": llm.key_status(cfg),
        "sources": [str(p) for p in cfg["paths"]["sources"]],
        "channel": {
            "name": cfg["channel"].get("name", "My Channel"),
            "niche": cfg["channel"].get("niche", "gaming & Twitch streams"),
            "tone": cfg["channel"].get("tone", "energetic"),
            "links": list(cfg["channel"].get("links", [])),
        },
        "shorts": {
            "framing": cfg["shorts"].get("framing", "split_cam"),
            "facecam_corner": cfg["shorts"].get("facecam_corner", "bottom_left"),
            "facecam_w": float(cfg["shorts"].get("facecam_w", 0.24)),
            "facecam_h": float(cfg["shorts"].get("facecam_h", 0.30)),
            "facecam_split": float(cfg["shorts"].get("facecam_split", 0.34)),
            "max_seconds": int(cfg["shorts"].get("max_seconds", 45)),
            "prefill": int(cfg["shorts"].get("prefill", 5)),
        },
        "clips": {
            "max_seconds": int(cfg["clips"].get("max_seconds", 90)),
            "compilation_min": int(cfg["clips"].get("compilation_min", 3)),
            "compilation_days": int(cfg["clips"].get("compilation_days", 7)),
        },
        "thumbnails": {
            "auto": bool(cfg["thumbnails"].get("auto", True)),
            "ai_enhance": bool(cfg["thumbnails"].get("ai_enhance", False)),
            "style": cfg["thumbnails"].get("style", "brass"),
        },
        "auto": {
            "polish_copy": bool(cfg["auto"].get("polish_copy", True)),
        },
        "copy": {
            "title_font": cfg["copy"].get("title_font", "Arial Black"),
            "title_font_file": cfg["copy"].get("title_font_file", ""),
        },
        "llm": {
            "provider": llm.provider(cfg),
            "model": cfg["llm"].get("model", "gemini-4-hydrogen"),
            "deep_model": cfg["llm"].get("deep_model", "gemini-4-neon"),
            "image_model": cfg["llm"].get("image_model", "gemini-nano-banana-3"),
        },
    }


def apply_settings(body: dict, root: Path = ROOT) -> dict:
    """Validate and save settings posted from the browser modal into user_settings.json."""
    patch: dict = {}
    if "sources" in body:
        raw = body["sources"]
        lines = raw.splitlines() if isinstance(raw, str) else list(raw or [])
        patch["paths"] = {"sources": [s.strip().strip('"') for s in lines if str(s).strip()]}
    if isinstance(body.get("channel"), dict):
        ch = body["channel"]
        tone = str(ch.get("tone", "energetic")).lower()
        if tone not in ("energetic", "chill", "factual"):
            tone = "energetic"
        links = ch.get("links", [])
        if isinstance(links, str):
            links = [ln.strip() for ln in links.splitlines() if ln.strip()]
        patch["channel"] = {
            "name": str(ch.get("name", "My Channel")).strip()[:80] or "My Channel",
            "niche": str(ch.get("niche", "gaming & Twitch streams")).strip()[:120] or "gaming & Twitch streams",
            "tone": tone,
            "links": [str(ln).strip() for ln in links if str(ln).strip()][:12],
        }
    if isinstance(body.get("shorts"), dict):
        sh = body["shorts"]
        framing = str(sh.get("framing", "split_cam")).lower()
        if framing not in ("split_cam", "smart", "zoom", "fill", "letterbox"):
            framing = "split_cam"
        corner = str(sh.get("facecam_corner", "bottom_left")).lower()
        if corner not in ("bottom_left", "bottom_right", "top_left", "top_right", "none"):
            corner = "bottom_left"
        patch["shorts"] = {
            "framing": framing,
            "facecam_corner": corner,
            "facecam_w": round(min(max(float(sh.get("facecam_w", 0.24)), 0.12), 0.45), 3),
            "facecam_h": round(min(max(float(sh.get("facecam_h", 0.30)), 0.12), 0.50), 3),
            "facecam_split": round(min(max(float(sh.get("facecam_split", 0.34)), 0.22), 0.48), 3),
            "max_seconds": min(max(int(sh.get("max_seconds", 45)), 15), 60),
            "prefill": min(max(int(sh.get("prefill", 5)), 1), 15),
        }
    if isinstance(body.get("clips"), dict):
        cl = body["clips"]
        patch["clips"] = {
            "max_seconds": min(max(int(cl.get("max_seconds", 90)), 15), 180),
            "compilation_min": min(max(int(cl.get("compilation_min", 3)), 2), 20),
            "compilation_days": min(max(int(cl.get("compilation_days", 7)), 1), 90),
        }
    if isinstance(body.get("thumbnails"), dict):
        th = body["thumbnails"]
        style = str(th.get("style", "brass")).lower()
        if style not in ("brass", "steel", "neon", "crimson"):
            style = "brass"
        patch["thumbnails"] = {
            "auto": bool(th.get("auto", True)),
            "ai_enhance": bool(th.get("ai_enhance", False)),
            "style": style,
        }
    if isinstance(body.get("auto"), dict):
        patch["auto"] = {"polish_copy": bool(body["auto"].get("polish_copy", True))}
    if isinstance(body.get("copy"), dict):
        cp = body["copy"]
        patch["copy"] = {
            "title_font": str(cp.get("title_font", "Arial Black")).strip()[:60] or "Arial Black",
            "title_font_file": str(cp.get("title_font_file", "")).strip().strip('"'),
        }
    return config.save_user_settings(patch, root=root)


# ------------------------------------------------------------------ data for the page

def _item_view(key: str, v: dict) -> dict:
    folder, video = Path(v["folder"]), Path(v["folder"]) / v["video"]
    up = v.get("youtube") if not (v.get("youtube") or {}).get("gone") else None
    fields = publish.post_fields(folder)
    fields["title"] = fields["title"] or v["title"]
    thumb = folder / "thumbnail.jpg"
    return {"key": key, **v, **fields, "youtube": up,
            "exists": video.exists(), "captions": (folder / "captions.srt").exists(),
            "has_thumb": thumb.exists(),
            "thumb_ts": int(thumb.stat().st_mtime) if thumb.exists() else 0,
            "stale": bool(up and video.exists() and youtube.stamp(video) != up.get("stamp"))}


def shelf(cfg: dict) -> dict:
    queue = publish.load_queue(cfg)
    recs = []
    for m in publish.library(cfg):
        items = [v for v in queue.values() if v["rec"] == m["id"]]
        recs.append({"id": m["id"], "name": m["name"], "start": m["start"], "duration": m["duration"],
                     "talk": publish.talk_label(m), "narrated": m["narrated"], "is_clip": bool(m.get("is_clip")),
                     "archived": bool(m.get("archived")),
                     "summary": m.get("summary", ""), "audio_mode": m.get("audio_mode", ""),
                     "track_corr": m.get("track_corr", 0.0), "beats": m["n_beats"],
                     "ready": sum(v["status"] == "ready" for v in items),
                     "staged": sum(v["status"] == "staged" for v in items),
                     "posted": sum(v["status"] == "posted" for v in items)})
    deep = cfg["llm"].get("deep_model", "")
    models = {
        "provider": llm.provider(cfg),
        "default": llm.active_model(cfg),
        "default_label": llm.display_name(llm.active_model(cfg)),
        "deep": deep,
        "deep_label": llm.display_name(deep) if deep else "Deep model",
        "image_label": llm.display_name(cfg["llm"].get("image_model", "")),
    }
    return {"recs": recs, "models": models,
            "needs_setup": _needs_setup(cfg),
            "channel_name": cfg["channel"].get("name", "My Channel"),
            "shorts_framing": cfg["shorts"].get("framing", "split_cam"),
            "n_clips": sum(1 for r in recs if r["is_clip"]),
            "total_ready": sum(v["status"] == "ready" for v in queue.values()),
            "total_staged": sum(v["status"] == "staged" for v in queue.values())}


def all_outbox(cfg: dict) -> dict:
    items = [_item_view(k, v) for k, v in publish.load_queue(cfg).items()]
    status_ord = {"ready": 0, "staged": 1, "posted": 2, "skipped": 3}
    items.sort(key=lambda v: v.get("made", ""), reverse=True)
    items.sort(key=lambda v: status_ord.get(v["status"], 9))
    return {"items": items}


def waveform(cfg: dict, rid: str, bins: int = 1600) -> dict:
    ctx = build.open_rec(cfg, rid)
    cache = ctx.folder / "wave.json"
    sig = [ctx.meta.get("size"), ctx.meta.get("mtime"), bins]
    if cache.exists():
        try:
            got = json.loads(cache.read_text(encoding="utf-8"))
            if got.get("sig") == sig:
                return got
        except (OSError, ValueError):
            pass
    peaks: list[float] = []
    src = Path(ctx.meta["source"])
    if ctx.meta.get("n_audio", 0) >= 1 and src.exists():
        import numpy as np
        stream = ctx.meta.get("mic_stream", 0) if ctx.meta["n_audio"] >= 2 else 0
        try:
            x = ff.pcm(src, stream, rate=4000)
            if len(x) >= bins:
                step = len(x) // bins
                blocks = x[:step * bins].reshape(bins, step)
                rms = np.sqrt((blocks ** 2).mean(axis=1))
                top = max(float(np.percentile(rms, 99)) if len(rms) else 1.0, 1e-4)
                peaks = [round(min(float(v / top), 1.0), 3) for v in rms]
        except Exception:
            peaks = []
    out = {"sig": sig, "duration": float(ctx.meta.get("duration", 0.0)), "peaks": peaks}
    try:
        cache.write_text(json.dumps(out), encoding="utf-8")
    except OSError:
        pass
    return out


def toggle_trims(cfg: dict, rid: str, sentence_ids: list[str], on: bool) -> list[str]:
    folder = cfg["paths"]["library"] / rid
    if not (folder / "meta.json").exists():
        raise ValueError("unknown recording")
    valid = {s["id"] for s in (ingest.load(folder, "sentences.json") or [])}
    clean = [str(s).upper() for s in sentence_ids if str(s).upper() in valid]
    if not clean:
        raise ValueError("no matching sentence ids")
    cur = set((ingest.load(folder, "trims.json") or {}).get("sentences", []))
    if on:
        cur.update(clean)
    else:
        cur.difference_update(clean)
    ordered = sorted(cur)
    ingest.save(folder, "trims.json", {"sentences": ordered})
    return ordered


def save_post(cfg: dict, key: str, body: dict) -> dict:
    queue = publish.load_queue(cfg)
    item = queue.get(key)
    if not item:
        raise ValueError("unknown item")
    folder = Path(item["folder"])
    title = str(body.get("title", "")).strip() if "title" in body else None
    desc = str(body.get("description", "")).strip() if "description" in body else None
    tags = body.get("tags")
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.replace("\n", ",").split(",") if t.strip()]
    publish.update_post(folder, title=title, description=desc, tags=tags)
    if title:
        item["title"] = title
        publish.save_queue(cfg, queue)
        publish.write_shelf(cfg)
    return _item_view(key, item)


def save_short_framing(cfg: dict, rid: str, sid: str, framing: str, focus_x: float = 0.5) -> dict:
    folder = cfg["paths"]["library"] / rid
    data = ingest.load(folder, "beats.json")
    if not data:
        raise ValueError("no beat list")
    if framing not in ("split_cam", "smart", "fill", "zoom", "letterbox"):
        raise ValueError("unknown framing mode")
    sh = next((s for s in data.get("shorts", []) if s["id"] == sid), None)
    if not sh:
        raise ValueError("unknown short")
    sh["framing"] = framing
    sh["focus_x"] = round(min(max(float(focus_x), 0.16), 0.84), 3)
    ingest.save(folder, "beats.json", data)
    return sh


def _segs(segs: list) -> list:
    return [[round(s.src_in, 3), round(s.src_out, 3), round(s.speed, 3), s.voice, bool(s.take)] for s in segs]


def _parts(s: dict, words: list, cuts: list[dict]) -> list | None:
    mine = [c for c in cuts if c["sentence"] == s["id"]]
    if not mine:
        return None
    out: list[list] = []
    for k in range(s["i0"], s["i1"] + 1):
        c = next((c for c in mine if c["i0"] <= k <= c["i1"]), None)
        tag, on = (c["id"], c.get("on", True)) if c else ("", True)
        if out and out[-1][1] == tag:
            out[-1][0] += " " + words[k]["word"]
        else:
            out.append([words[k]["word"], tag, on])
    return out


def _feedback_view(cfg: dict, rid: str, fb: dict, mem: dict) -> dict:
    return {"made": fb["made"], "source": fb["source"], "session": fb["session"],
            "model": fb.get("model", ""), "pictures": fb.get("pictures", False),
            "habits": [feedback.habit_text(h) for h in fb.get("habits", [])],
            "trends": coach.trends(mem, rid), "recurring": coach.recurring(mem, rid),
            "notes": [n["text"] for n in mem["notes"]],
            "remembered": len(mem["verdicts"]), "sessions": len(mem["sessions"])}


def _beat_feedback(fb: dict | None, b: dict, rid: str, verdicts: dict) -> dict | None:
    got = feedback.for_beat(fb, b)
    if not got:
        return None
    tips = [{**t, "verdict": verdicts.get(coach.tip_key(rid, b["id"], t), {}).get("verdict", "")} for t in got["tips"]]
    return {**got, "tips": tips}


def set_archived(cfg: dict, rids: list[str], archived: bool) -> int:
    """Mark one or more library recordings archived/hidden from the active sidebar (without deleting files)."""
    count = 0
    for rid in rids:
        rid = str(rid or "")
        if not rid or "/" in rid or "\\" in rid or rid in (".", ".."):
            raise ValueError("unknown recording")
        folder = cfg["paths"]["library"] / rid
        meta = ingest.load(folder, "meta.json")
        if not meta:
            raise ValueError(f"unknown recording: {rid}")
        meta["archived"] = bool(archived)
        ingest.save(folder, "meta.json", meta)
        count += 1
    if not count:
        raise ValueError("no recordings specified")
    return count


def recording(cfg: dict, rid: str) -> dict:
    ctx = build.open_rec(cfg, rid)
    fps = ctx.fps
    trimmed = ctx.trimmed_ids
    default_frame = cfg["shorts"].get("framing", "split_cam")
    out: dict = {"meta": {k: ctx.meta.get(k) for k in ("id", "name", "start", "duration", "narrated", "is_clip",
                                                         "archived", "summary", "talk_ratio", "n_audio", "audio_mode", "track_corr")},
                 "source": ctx.meta["source"], "source_exists": Path(ctx.meta["source"]).exists(),
                 "has_outbox": (cfg["paths"]["outbox"] / rid).is_dir(),
                 "proxy": (ctx.folder / "proxy.mp4").exists(), "beats": [], "shorts": [], "order": [],
                 "takes": [], "trimmed": sorted(trimmed), "moments": None, "items": [],
                 "director": ingest.load(ctx.folder, "director_notes.json"),
                 "clip_text": " ".join(s["text"] for s in ctx.sentences)[:800] if ctx.meta.get("is_clip") else ""}
    index = {s["id"]: i for i, s in enumerate(ctx.sentences)}
    fb = ingest.load(ctx.folder, "feedback.json")
    mem = coach.load(cfg)
    verdicts = coach.verdicts_for(mem, rid)
    all_cuts = (ctx.stumbles or {}).get("cuts", [])
    out["stumbles"] = None if ctx.stumbles is None else {
        "count": sum(c.get("on", True) for c in all_cuts), "off": sum(not c.get("on", True) for c in all_cuts),
        "saved": stumbles_mod.saved(ctx.stumbles), "applied": cfg["stumbles"]["apply"]}
    if ctx.data:
        out["order"] = ctx.data.get("order") or [b["id"] for b in ctx.data["beats"]]
        if fb and any(feedback.for_beat(fb, b) for b in ctx.data["beats"]):
            out["feedback"] = _feedback_view(cfg, rid, fb, mem)
        for b in ctx.data["beats"]:
            t0, t1 = beats_mod.window(ctx.sentences, b["first"], b["last"])
            segs = beats_mod.beat_segs(b, ctx.sentences, ctx.spans, cfg, pieces=ctx.pieces, cuts=ctx.cuts)
            sents = ctx.sentences[index[b["first"]]: index[b["last"]] + 1]
            ids = {x["id"] for x in sents}
            mine = [c for c in all_cuts if c["sentence"] in ids]
            out["beats"].append({**b, "t0": round(t0, 2), "t1": round(t1, 2), "len": round(edl.total(segs, fps), 1),
                                 "segs": _segs(segs), "retaken": any(s.take for s in segs),
                                 "fb": _beat_feedback(fb, b, rid, verdicts),
                                 "cuts": [{k: c[k] for k in ("id", "sentence", "words", "why")} | {"on": c.get("on", True)}
                                          for c in mine],
                                 "sentences": [{"id": s["id"], "start": s["start"], "end": s["end"], "text": s["text"],
                                                "trimmed": s["id"] in trimmed,
                                                "parts": _parts(s, ctx.words, mine)} for s in sents]})
        for s in ctx.data["shorts"]:
            t0, t1 = beats_mod.window(ctx.sentences, s["first"], s["last"])
            segs = beats_mod.short_segs(s, ctx.sentences, ctx.spans, cfg, pieces=ctx.pieces, cuts=ctx.cuts)
            out["shorts"].append({**s, "framing": s.get("framing") or default_frame, "focus_x": s.get("focus_x", 0.5),
                                  "t0": round(t0, 2), "t1": round(t1, 2),
                                  "len": round(edl.total(segs, fps), 1), "segs": _segs(segs)})
    out["takes"] = [{"n": n, "orig": p["orig"], "text": p["text"], "file": Path(p["file"]).name}
                    for n, p in enumerate(ctx.pieces, 1)]
    moments = ctx.folder / "moments.txt"
    if moments.exists():
        out["moments"] = moments.read_text(encoding="utf-8")
    for key, v in publish.load_queue(cfg).items():
        if v["rec"] == rid:
            out["items"].append(_item_view(key, v))
    order = {"compilation": 0, "highlights": 1, "topic": 2, "short": 3, "archive": 4}
    out["items"].sort(key=lambda v: (order.get(v["kind"], 9), v["title"]))
    return out


def save_marks(cfg: dict, rid: str, body: dict) -> None:
    folder = cfg["paths"]["library"] / rid
    data = ingest.load(folder, "beats.json")
    if not data:
        raise ValueError("no beat list")
    for b in data["beats"]:
        new = body.get("beats", {}).get(b["id"])
        if new:
            b["marks"] = "".join(c for c in new.get("marks", "") if c in "kt")
            b["title"] = (new.get("title") or b["title"]).strip()[:120]
    for s in data["shorts"]:
        new = body.get("shorts", {}).get(s["id"])
        if new:
            s["mark"] = "s" if new.get("mark") == "s" else "-"
            s["hook"] = (new.get("hook") or s["hook"]).strip()[:120]
    ids = [b["id"] for b in data["beats"]]
    order = [i for i in body.get("order", []) if i in ids]
    data["order"] = order + [i for i in ids if i not in order]
    ingest.save(folder, "beats.json", data)
    ctx = build.open_rec(cfg, rid)
    (folder / "beats.txt").write_text(
        beats_mod.review_text(ctx.meta, data, ctx.sentences, ctx.spans, cfg), encoding="utf-8")


def make_proxy(cfg: dict, rid: str, log=print) -> Path:
    ctx = build.open_rec(cfg, rid)
    out = ctx.folder / "proxy.mp4"
    lv = render.levels(ctx.meta, cfg, ctx.folder)
    if ctx.meta["n_audio"] >= 2 and not render.is_mixed(ctx.meta):
        mic, game = ctx.meta["mic_stream"], 1 - ctx.meta["mic_stream"]
        audio = (f"[0:a:{mic}]volume={lv['mic_gain']:.2f}dB[m];[0:a:{game}]volume={lv['game_gain']:.2f}dB[g];"
                 f"[m][g]amix=inputs=2:normalize=0:duration=longest[a]")
    elif ctx.meta["n_audio"] >= 1:
        stream = ctx.meta.get("mic_stream", 0) if ctx.meta["n_audio"] >= 2 else 0
        audio = f"[0:a:{stream}]volume={lv['game_gain']:.2f}dB[a]"
    else:
        audio = "anullsrc=r=48000:cl=stereo[a]"
    tmp = out.with_suffix(".part.mp4")
    t = time.time()
    encoder = (["-c:v", "h264_nvenc", "-preset", "p2", "-rc", "vbr", "-cq", "30", "-b:v", "0"]
               if ff.nvenc_available() else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "28"])
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", ctx.meta["source"], "-filter_complex",
           f"[0:v]fps=30,scale=-2:540[v];{audio}", "-map", "[v]", "-map", "[a]", *encoder,
           "-g", "30", "-bf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "48000"]
    if ctx.meta["n_audio"] == 0:
        cmd.append("-shortest")
    ff.run(cmd + ["-movflags", "+faststart", tmp])
    tmp.replace(out)
    log(f"preview copy of {rid} made in {time.time() - t:.0f}s")
    return out


# ------------------------------------------------------------------ http

def _inside(path: Path, *roots: Path) -> bool:
    try:
        resolved = path.resolve()
        return any(resolved.is_relative_to(r.resolve()) for r in roots)
    except OSError:
        return False


def where(cfg: dict, body: dict) -> Path:
    if body.get("key"):
        item = publish.load_queue(cfg).get(body["key"])
        if not item:
            raise ValueError("unknown item")
        video = Path(item["folder"]) / item["video"]
        return video if video.exists() else Path(item["folder"])
    rid, what = body.get("rec", ""), body.get("what")
    folder = cfg["paths"]["library"] / rid
    meta = ingest.load(folder, "meta.json") if rid and "/" not in rid and "\\" not in rid else None
    if not meta:
        raise ValueError("unknown recording")
    if what == "source":
        return Path(meta["source"])
    if what == "outbox":
        return cfg["paths"]["outbox"] / rid
    if what == "work":
        return folder
    raise ValueError("unknown place")


def show(path: Path) -> None:
    if path.is_dir():
        subprocess.Popen(["explorer", str(path)])
    elif path.exists():
        subprocess.Popen(f'explorer /select,"{path}"')
    elif path.parent.is_dir():
        subprocess.Popen(["explorer", str(path.parent)])
        raise ValueError(f"{path.name} is no longer there; opened its folder")
    else:
        raise ValueError(f"{path} is no longer there")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _json(self, data, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: Path) -> None:
        if not path.is_file():
            self._json({"error": "not found"}, 404)
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else end
            else:
                start = max(size - int(m.group(2)), 0)
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 16, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionError, OSError):
            pass

    def do_GET(self) -> None:
        cfg = self.server.cfg
        url = urllib.parse.urlparse(self.path)
        parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/")]
        query = urllib.parse.parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                body = PAGE.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif parts[:2] == ["api", "shelf"]:
                self._json(shelf(cfg))
            elif parts[:2] == ["api", "settings"]:
                self._json(settings_view(cfg))
            elif parts[:2] == ["api", "outbox"]:
                self._json(all_outbox(cfg))
            elif parts[:2] == ["api", "jobs"]:
                self._json(jobs_view())
            elif parts[:2] == ["api", "yt"]:
                self._json(youtube.status(cfg))
            elif parts[:2] == ["api", "rec"] and len(parts) == 3:
                self._json(recording(cfg, parts[2]))
            elif parts[:2] == ["api", "wave"] and len(parts) == 3:
                self._json(waveform(cfg, parts[2]))
            elif parts[:2] == ["media", "thumb"] and len(parts) == 3:
                self._file(cfg["paths"]["library"] / parts[2] / "thumb.jpg")
            elif parts[:2] == ["media", "proxy"] and len(parts) == 3:
                self._file(cfg["paths"]["library"] / parts[2] / "proxy.mp4")
            elif parts[:2] == ["media", "item"]:
                item = publish.load_queue(cfg).get(query.get("key", [""])[0])
                path = Path(item["folder"]) / item["video"] if item else Path("missing")
                if item and _inside(path, cfg["paths"]["outbox"]):
                    self._file(path)
                else:
                    self._json({"error": "not found"}, 404)
            elif parts[:2] == ["media", "item_thumb"]:
                item = publish.load_queue(cfg).get(query.get("key", [""])[0])
                path = Path(item["folder"]) / "thumbnail.jpg" if item else Path("missing")
                if item and _inside(path, cfg["paths"]["outbox"]):
                    self._file(path)
                else:
                    self._json({"error": "not found"}, 404)
            else:
                self._json({"error": "not found"}, 404)
        except SystemExit as exc:
            self._json({"error": str(exc)}, 404)
        except Exception as exc:
            self._json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)

    def do_POST(self) -> None:
        cfg = self.server.cfg
        url = urllib.parse.urlparse(self.path)
        parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/")]
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            self._json({"error": "requests are only accepted from the app's own page"}, 403)
            return
        try:
            if parts[:3] == ["api", "yt", "secret"]:
                youtube.save_client(cfg, raw)
                self._json(youtube.status(cfg))
                return
            if parts[:2] == ["api", "take"] and len(parts) == 4:
                rid, beat = parts[2], parts[3]
                folder = cfg["paths"]["library"] / rid / "voice"
                if not (cfg["paths"]["library"] / rid / "meta.json").exists() or not re.fullmatch(r"B\d+|auto", beat):
                    raise ValueError("unknown recording or beat")
                query = urllib.parse.parse_qs(url.query)
                mode, only = query.get("mode", [""])[0], query.get("only", [""])[0]
                if only and not re.fullmatch(r"S\d+(-S\d+)?", only):
                    raise ValueError("which sentences?")
                folder.mkdir(exist_ok=True)
                upload = folder / f"browser {time.strftime('%Y-%m-%d %H-%M-%S')}.webm"
                upload.write_bytes(raw)
                args = ["say", rid] + ([beat] if beat != "auto" else []) + ["--file", str(upload)]
                if only:
                    args += ["--only", only]
                elif mode in ("whole", "patch"):
                    args.append("--" + mode)
                self._json(submit(args, f"Re-record {beat if beat != 'auto' else 'narration'}"))
                return
            body = json.loads(raw or b"{}")
            if parts[:2] == ["api", "settings"]:
                self.server.cfg = apply_settings(body)
                self._json(settings_view(self.server.cfg))
            elif parts[:2] == ["api", "gemini_key"]:
                st = llm.save_api_key(cfg, str(body.get("key", "")))
                self._json({"gemini_key": st, "needs_setup": _needs_setup(cfg)})
            elif parts[:2] == ["api", "rec"] and len(parts) == 4 and parts[3] == "marks":
                save_marks(cfg, parts[2], body)
                self._json({"ok": True})
            elif parts[:2] == ["api", "job"]:
                self._json(self._job(cfg, body))
            elif parts[:2] == ["api", "posted"]:
                queue = publish.load_queue(cfg)
                item = queue.get(body.get("key", ""))
                if not item:
                    raise ValueError("unknown item")
                publish.set_posted(item, bool(body.get("posted")))
                publish.save_queue(cfg, queue)
                publish.write_shelf(cfg)
                self._json({"ok": True})
            elif parts[:2] == ["api", "skip"]:
                queue = publish.load_queue(cfg)
                item = queue.get(body.get("key", ""))
                if not item:
                    raise ValueError("unknown item")
                publish.set_skipped(item, bool(body.get("skipped")))
                publish.save_queue(cfg, queue)
                publish.write_shelf(cfg)
                self._json({"ok": True})
            elif parts[:2] == ["api", "trim"]:
                rid = body.get("rec", "")
                if not rid or "/" in rid or "\\" in rid:
                    raise ValueError("unknown recording")
                ids = body.get("sentences") or ([body["id"]] if body.get("id") else [])
                ordered = toggle_trims(cfg, rid, ids, bool(body.get("on", True)))
                self._json({"ok": True, "trimmed": ordered})
            elif parts[:2] == ["api", "post"]:
                self._json(save_post(cfg, str(body.get("key", "")), body))
            elif parts[:2] == ["api", "short_framing"]:
                rid = body.get("rec", "")
                if not rid or "/" in rid or "\\" in rid:
                    raise ValueError("unknown recording")
                self._json(save_short_framing(cfg, rid, str(body.get("id", "")),
                                              str(body.get("framing", "split_cam")),
                                              float(body.get("focus_x", 0.5))))
            elif parts[:2] == ["api", "stumble"]:
                rid = body.get("rec", "")
                folder = cfg["paths"]["library"] / rid
                data = ingest.load(folder, "stumbles.json") if rid and "/" not in rid and "\\" not in rid else None
                cut = next((c for c in (data or {}).get("cuts", []) if c["id"] == body.get("id")), None)
                if not cut:
                    raise ValueError("unknown stumble")
                cut["on"] = bool(body.get("on"))
                ingest.save(folder, "stumbles.json", data)
                self._json({"ok": True})
            elif parts[:3] == ["api", "coach", "note"]:
                mem = coach.drop_note(cfg, int(body["drop"])) if "drop" in body else coach.add_note(cfg, str(body.get("text", "")))
                self._json({"notes": [n["text"] for n in mem["notes"]]})
            elif parts[:2] == ["api", "verdict"]:
                rid, bid = body.get("rec", ""), body.get("beat", "")
                fb = ingest.load(cfg["paths"]["library"] / rid, "feedback.json") if rid and "/" not in rid and "\\" not in rid else None
                tips = ((fb or {}).get("beats", {}).get(bid) or {}).get("tips", [])
                n = int(body.get("tip", -1))
                if not 0 <= n < len(tips):
                    raise ValueError("unknown tip")
                coach.set_verdict(cfg, rid, bid, tips[n], str(body.get("verdict", "")), str(body.get("why", "")))
                self._json({"ok": True})
            elif parts[:2] == ["api", "discard"]:
                publish.discard(cfg, body.get("key", ""))
                self._json({"ok": True})
            elif parts[:2] == ["api", "archive"]:
                rids = body.get("recs") if isinstance(body.get("recs"), list) else ([body["rec"]] if body.get("rec") else [])
                n = set_archived(cfg, rids, bool(body.get("archived", True)))
                self._json({"ok": True, "count": n})
            elif parts[:2] == ["api", "show"]:
                show(where(cfg, body))
                self._json({"ok": True})
            elif parts[:3] == ["api", "yt", "login"]:
                self._json({"url": youtube.begin_login(cfg)})
            elif parts[:3] == ["api", "yt", "logout"]:
                youtube.logout(cfg)
                self._json(youtube.status(cfg))
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:
            self._json({"error": f"{exc}"}, 400)

    @staticmethod
    def _job(cfg: dict, body: dict) -> dict:
        cmd, rid = body.get("cmd"), body.get("rec", "")
        if cmd == "factory":
            args = ["factory"] + (["--compile"] if body.get("compile") else [])
            return submit(args, "Autopilot: Produce All")
        if cmd == "compile":
            args = ["compile"]
            if body.get("days"):
                args += ["--days", str(int(body["days"]))]
            return submit(args, "Compile recent Twitch Clips")
        if cmd == "auto":
            return submit(["auto"], "Scan for new recordings")
        if cmd == "yt_sync":
            return submit(["yt", "sync"], "Check YouTube")
        if cmd == "stage_all_global":
            return submit(["stage", "", "--all"], "Stage all ready videos on YouTube")
        if cmd == "stage":
            item = publish.load_queue(cfg).get(body.get("key", ""))
            if not item:
                raise ValueError("unknown item")
            return submit(["stage", "--key", body["key"]], f"Stage on YouTube: {item['title'][:50]}")
        if cmd == "thumb":
            item = publish.load_queue(cfg).get(body.get("key", ""))
            if not item:
                raise ValueError("unknown item")
            ai = bool(body.get("ai"))
            args = ["thumb", "--key", body["key"]] + (["--ai"] if ai else [])
            return submit(args, ("AI Thumbnail: " if ai else "Make thumbnail: ") + item["title"][:45])
        if cmd == "copy":
            item = publish.load_queue(cfg).get(body.get("key", ""))
            if not item:
                raise ValueError("unknown item")
            return submit(["copy", "--key", body["key"]], f"Polish copy: {item['title'][:45]}")
        if not (cfg["paths"]["library"] / rid / "meta.json").exists():
            raise ValueError("unknown recording")
        if cmd == "clip":
            framing = str(body.get("framing", ""))
            args = ["clip", rid] + (["--framing", framing] if framing in ("split_cam", "smart", "zoom", "fill", "letterbox") else [])
            return submit(args, f"Make Short from Clip ({rid[:24]})")
        if cmd == "stage_all":
            return submit(["stage", rid + "/", "--all"], "Stage everything ready on YouTube")
        if cmd == "beats":
            return submit(["beats", rid] + (["--force"] if body.get("force") else []), "Make the beat list")
        if cmd == "direct":
            args = ["direct", rid] + (["--ai-thumb"] if body.get("ai_thumb") else [])
            return submit(args, "AI Director: Highlights + Shorts")
        if cmd == "feedback":
            deep, one = bool(body.get("deep")), str(body.get("beat", ""))
            if one and not re.fullmatch(r"B\d+", one):
                raise ValueError("which beat?")
            args = ["feedback", rid] + (["--force"] if body.get("force") or deep else []) + (["--deep"] if deep else [])
            if one:
                args = ["feedback", rid, "--beat", one] + (["--deep"] if deep else [])
            deep_lbl = llm.display_name(cfg["llm"].get("deep_model", ""))
            return submit(args, ("Close look: " + one if one else "Narration feedback") + (f" ({deep_lbl})" if deep else ""))
        if cmd == "stumbles":
            return submit(["stumbles", rid] + (["--force"] if body.get("force") else []), "Find stumbles")
        if cmd == "proxy":
            return submit(["proxy", rid], "Make preview copy")
        if cmd == "cut":
            what = body.get("what", "all")
            if what not in ("all", "archive", "highlights", "topics", "shorts"):
                raise ValueError("unknown cut")
            only = body.get("only")
            args = ["cut", rid, what] + (["--only", only] if only and re.fullmatch(r"B\d+|SH\d+", only) else [])
            return submit(args, f"Render {only or what}")
        if cmd == "drop_take":
            which = str(body.get("which", ""))
            if not re.fullmatch(r"\d+|all|B\d+", which):
                raise ValueError("which take?")
            return submit(["takes", rid, "--drop", which], "Bring back original voice")
        raise ValueError("unknown command")


def serve(open_browser: bool = True) -> None:
    cfg = config.load()
    url = f"http://127.0.0.1:{PORT}/"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Cutting Room is already running: {url}")
        if open_browser:
            webbrowser.open(url)
        return
    server.cfg = cfg
    threading.Thread(target=_worker, daemon=True).start()
    print(f"Cutting Room is running at {url}  (close this window to stop it)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
