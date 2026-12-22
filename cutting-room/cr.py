"""Cutting Room (Streamer Edition) command line.

    python cr.py factory              Autopilot: ingest new VODs & Twitch Clips, render Highlights +
                                      Shorts + Clip Shorts, generate thumbnails, polish copy
    python cr.py clip <rec>           turn one Twitch Clip (<= 90s) straight into a 9:16 Short
    python cr.py compile              stitch recent Twitch Clips into a 1080p60 Compilation
    python cr.py auto                 ingest new recordings, analyse VODs, archive cut
    python cr.py cut <rec> [what]     render cuts from beats.txt (all|archive|highlights|topics|shorts)
    python cr.py thumb <rec> [--ai]   generate thumbnail.jpg for outbox items
    python cr.py copy <target>        polish post.md title, description, and tags with Gemini
    python cr.py stage [text] [--all] upload outbox items to YouTube as private drafts
    python cr.py ui                   open the local web app in your browser
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from cuttingroom import beats as beats_mod
from cuttingroom import build, coach, config, director, ff, ingest, llm, publish, thumbs, voice, youtube
from cuttingroom import feedback as feedback_mod
from cuttingroom import stumbles as stumbles_mod


def log(msg: str) -> None:
    print(msg, flush=True)


def resolve(cfg: dict, name: str) -> str:
    recs = publish.library(cfg)
    if not recs:
        sys.exit("the library is empty: add a folder in Settings and run `cr ingest` or `cr factory`")
    if name == "latest":
        return recs[0]["id"]
    hits = [m["id"] for m in recs if name.lower() in m["id"].lower() or name.lower() in m["name"].lower()]
    exact = [h for h in hits if h == name]
    if len(exact) == 1 or len(hits) == 1:
        return (exact or hits)[0]
    sys.exit(f"'{name}' matches {len(hits)} recordings" + (": " + ", ".join(hits[:8]) if hits else ""))


def cmd_ingest(cfg: dict, args) -> list[dict]:
    files = [Path(p) for p in args.files] if getattr(args, "files", None) else ingest.find_sources(cfg)
    if not files:
        log("no recordings found in your Inbox folders (add folders in Settings)")
    metas = []
    for f in files:
        if not f.exists():
            log(f"not found: {f}")
            continue
        if not ingest.is_settled(f):
            log(f"skip {f.name}: still being written")
            continue
        t = time.time()
        try:
            meta = ingest.ingest(f, cfg, force=getattr(args, "force", False))
        except Exception as exc:
            log(f"ERROR {f.name}: {exc}")
            continue
        took = time.time() - t
        if took > 0.5:
            kind = "Twitch clip" if meta.get("is_clip") else (
                publish.talk_label(meta) + (f" talk, {meta['n_sentences']} sentences" if meta["narrated"] else "")
            )
            log(f"ingested {meta['id']}  ({beats_mod.span_len(meta['duration'])}, {kind}, {took:.0f}s)")
        metas.append(meta)
    return metas


def _has_ai(cfg: dict) -> bool:
    if llm.provider(cfg) == "gemini_sdk":
        return bool(llm.get_api_key(cfg))
    return True


def analyse(cfg: dict, rid: str, force: bool = False, no_model: bool = False) -> None:
    ctx = build.open_rec(cfg, rid)
    use_model = not no_model and _has_ai(cfg)
    if not ctx.meta["narrated"]:
        if use_model and llm.is_gemini(cfg):
            t = time.time()
            vis = beats_mod.ask_model_silent(ctx.meta, ctx.folder, cfg, log)
            if vis and vis.get("moments"):
                ingest.save(ctx.folder, "visual_moments.json", vis)
                if vis.get("summary"):
                    ctx.meta["summary"] = vis["summary"]
                    ingest.save(ctx.folder, "meta.json", ctx.meta)
                lines = [f"# Visual moments (Gemini): {rid}", f"# {vis.get('summary', '')}", ""]
                for m in vis["moments"]:
                    lines.append(f"{m['id']}  {beats_mod.clock(m['start'])}-{beats_mod.clock(m['end'])}"
                                 f"  *{m['score']}  {m['title']}  ::  {m['summary']}")
                (ctx.folder / "moments.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
                log(f"{rid}: {len(vis['moments'])} visual moments found by Gemini ({time.time() - t:.0f}s)")
                return
        log(f"{rid}: no narration detected (add a Gemini API key in Settings to scan silent gameplay)")
        return
    review = ctx.folder / "beats.txt"
    if ctx.data and not force:
        log(f"{rid}: already analysed ({len(ctx.data['beats'])} beats); --force to redo")
        return
    t = time.time()
    media = None
    if use_model and llm.is_gemini(cfg):
        dur = float(ctx.meta.get("duration", 0.0))
        fps = 2 if dur <= 300 else 1
        clip = llm.make_review_clip(ctx.meta, ctx.folder, fps=fps, height=360, name=f"session_{fps}fps.mp4", log=log)
        media = [clip] if clip else None
    data = (beats_mod.fallback(ctx.sentences) if not use_model
            else beats_mod.ask_model(ctx.sentences, cfg, log, media=media, cache_dir=ctx.folder))
    beats_mod.prefill(data, ctx.sentences, ctx.spans, cfg)
    ingest.save(ctx.folder, "beats.json", data)
    if review.exists():
        review.replace(ctx.folder / "beats.prev.txt")
    review.write_text(beats_mod.review_text(ctx.meta, data, ctx.sentences, ctx.spans, cfg), encoding="utf-8")
    for stale in ("feedback.json", "feedback.txt"):
        (ctx.folder / stale).unlink(missing_ok=True)
    if data.get("summary"):
        ctx.meta["summary"] = data["summary"]
        ingest.save(ctx.folder, "meta.json", ctx.meta)
    log(f"{rid}: {len(data['beats'])} beats, {len(data['shorts'])} Short candidates "
        f"({data['source']}, {time.time() - t:.0f}s)")


def feedback(cfg: dict, rid: str, force: bool = False, no_model: bool = False, show: bool = True,
             deep: bool = False, beat: str = "") -> None:
    ctx = build.open_rec(cfg, rid)
    if not ctx.data:
        log(f"{rid}: no beat list yet")
        return
    out = ctx.folder / "feedback.txt"
    have = ingest.load(ctx.folder, "feedback.json")
    model = cfg["llm"]["deep_model"] if deep else ""
    if beat:
        beat = beat.upper()
        if not any(b["id"] == beat for b in ctx.data["beats"]):
            sys.exit(f"{rid} has no beat {beat}")
        if not have or not all(feedback_mod.for_beat(have, b) for b in ctx.data["beats"]):
            log("no feedback for the session yet: making it first")
            have = feedback_mod.build(ctx.data, ctx.sentences, ctx.spans, cfg, log, folder=ctx.folder, meta=ctx.meta)
        t = time.time()
        log(f"{rid} {beat}: a close look with {feedback_mod.model_name(cfg, model)}")
        if not feedback_mod.deepen(have, ctx.data, beat, ctx.sentences, ctx.spans, cfg, ctx.folder, ctx.meta, model, log):
            sys.exit("the model gave no usable answer; nothing was changed")
        ingest.save(ctx.folder, "feedback.json", have)
        out.write_text(feedback_mod.text(rid, ctx.data, have), encoding="utf-8")
        got = have["beats"][beat]
        log(f"{rid} {beat}: {len(got['tips'])} tips ({time.time() - t:.0f}s)")
        return
    if not have or force or not all(feedback_mod.for_beat(have, b) for b in ctx.data["beats"]):
        t = time.time()
        have = feedback_mod.build(ctx.data, ctx.sentences, ctx.spans, cfg, log, no_model or not _has_ai(cfg),
                                  folder=ctx.folder, meta=ctx.meta, model=model)
        ingest.save(ctx.folder, "feedback.json", have)
        out.write_text(feedback_mod.text(rid, ctx.data, have), encoding="utf-8")
        if have["source"] == "model":
            coach.record_feedback(cfg, rid, ctx.meta["start"][:10], have)
        rework = sum(v["rework"] in ("part", "all") for v in have["beats"].values())
        log(f"{rid}: feedback on {len(have['beats'])} beats, {rework} worth reworking ({time.time() - t:.0f}s)")
    if show and out.exists():
        log("")
        log(out.read_text(encoding="utf-8"))


def stumbles(cfg: dict, rid: str, force: bool = False, toggle: str = "", on: bool = True) -> None:
    ctx = build.open_rec(cfg, rid)
    if not ctx.meta["narrated"] or not ctx.sentences:
        log(f"{rid}: no narration, so no stumbles")
        return
    if toggle:
        if not ctx.stumbles:
            sys.exit(f"{rid}: no stumbles found yet")
        hits = [c for c in ctx.stumbles["cuts"] if toggle.lower() in ("all", c["id"].lower())]
        if not hits:
            sys.exit(f"{rid} has no stumble {toggle}")
        for c in hits:
            c["on"] = on
        ingest.save(ctx.folder, "stumbles.json", ctx.stumbles)
        log(f"{len(hits)} stumble cut(s) {'on' if on else 'off'}")
        return
    if ctx.stumbles and not force:
        log(f"{rid}: {len(ctx.stumbles['cuts'])} stumbles already found")
        return
    if not _has_ai(cfg):
        log(f"{rid}: skipping stumble detection (no Gemini API key set)")
        return
    t = time.time()
    has_clean_mic = ctx.meta.get("n_audio", 0) >= 2 and ctx.meta.get("audio_mode", "separate") == "separate"
    audio = stumbles_mod.mic_reader(ctx.meta) if has_clean_mic and Path(ctx.meta["source"]).exists() else None
    found = stumbles_mod.find(ctx.sentences, ctx.words, ctx.spans, cfg, coach.notes_text(cfg), log, audio)
    if ctx.stumbles and found["source"] == "model":
        off = {(c["sentence"], c["words"]) for c in ctx.stumbles["cuts"] if not c.get("on", True)}
        for c in found["cuts"]:
            c["on"] = (c["sentence"], c["words"]) not in off
    ingest.save(ctx.folder, "stumbles.json", found)
    coach.record_stumbles(cfg, rid, found)
    log(f"{rid}: {len(found['cuts'])} stumbles to cut, {stumbles_mod.saved(found):.1f}s saved ({time.time() - t:.0f}s)")


def cut(cfg: dict, rid: str, what: str, only: str | None = None) -> None:
    ctx = build.open_rec(cfg, rid)
    log(f"cutting {rid}: {what}")
    if what in ("all", "archive"):
        build.archive(ctx, log)
    if what in ("all", "highlights"):
        build.highlights(ctx, log)
    if what in ("all", "topics"):
        build.topics(ctx, only, log)
    if what in ("all", "shorts"):
        build.shorts(ctx, only, log)
    publish.write_shelf(cfg)


def _item_transcript(folder: Path, key: str, ctx) -> str:
    """Extract the exact transcript of one outbox item (from its SRT or beat/short sentence slice)."""
    srt = folder / "captions.srt"
    if srt.exists():
        lines = [ln.strip() for ln in srt.read_text(encoding="utf-8", errors="replace").splitlines()
                 if ln.strip() and not ln.strip().isdigit() and "-->" not in ln]
        if lines:
            return " ".join(lines)
    if ctx and ctx.data and ctx.sentences:
        slug = key.split("/")[-1]
        index = {s["id"]: i for i, s in enumerate(ctx.sentences)}
        m = re.match(r"^(?:topic-(B\d+)|short-(SH\d+))", slug)
        if m:
            bid, sid = m.group(1), m.group(2)
            pool = ctx.data.get("beats", []) if bid else ctx.data.get("shorts", [])
            want = bid or sid
            entry = next((x for x in pool if x["id"] == want), None)
            if entry and entry["first"] in index and entry["last"] in index:
                return " ".join(s["text"] for s in ctx.sentences[index[entry["first"]]: index[entry["last"]] + 1])
    return " ".join(s["text"] for s in (ctx.sentences if ctx else []))


def polish_keys(cfg: dict, keys: list[str], extra_transcripts: dict[str, str] | None = None) -> None:
    if not keys or not _has_ai(cfg):
        return
    queue = publish.load_queue(cfg)
    changed = False
    for k in keys:
        it = queue.get(k)
        if not it:
            continue
        folder = Path(it["folder"])
        tx = (extra_transcripts or {}).get(k, "")
        if not tx:
            ctx = build.open_rec(cfg, it["rec"]) if (cfg["paths"]["library"] / it["rec"] / "meta.json").exists() else None
            tx = _item_transcript(folder, k, ctx)
        try:
            res = thumbs.polish_copy(folder, it["kind"], tx, cfg, log=log)
            it["title"] = res["title"]
            changed = True
        except Exception as exc:
            log(f"  [copy] skipped {k}: {exc}")
    if changed:
        publish.save_queue(cfg, queue)
        publish.write_shelf(cfg)


def cmd_clip(cfg: dict, rid: str, framing: str = "", polish: bool = True) -> dict:
    ctx = build.open_rec(cfg, rid)
    log(f"clip -> vertical Short: {rid}")
    facts = build.clip_short(ctx, framing=framing, log=log)
    if facts and polish and cfg.get("auto", {}).get("polish_copy", True):
        polish_keys(cfg, [f"{rid}/clip-short"])
    publish.write_shelf(cfg)
    return facts


def cmd_compile(cfg: dict, days: int | None = None, title: str = "", polish: bool = True) -> dict:
    log("building Twitch Clip compilation...")
    res = build.compile_clips(cfg, days=days, title=title, log=log)
    if res and polish and cfg.get("auto", {}).get("polish_copy", True):
        polish_keys(cfg, [res["key"]], {res["key"]: res.get("transcript", "")})
    return res


def cmd_factory(cfg: dict, args) -> None:
    """One-click Autopilot / Volume mode for streamers.

    Ingests all new VODs & Twitch Clips, turns every new Clip into a vertical Short,
    analyses new VODs and renders Highlights + top Shorts (with thumbnails), optionally builds
    a Weekly Clip Compilation, and polishes all titles/descriptions/tags with Gemini.
    """
    log("=== Autopilot: Produce All ===")
    metas = cmd_ingest(cfg, args)
    before_keys = set(publish.load_queue(cfg).keys())
    polish_on = bool(cfg.get("auto", {}).get("polish_copy", True)) and _has_ai(cfg)
    clip_count = 0
    vod_count = 0

    for meta in metas:
        if meta.get("archived"):
            continue
        rid = meta["id"]
        queue = publish.load_queue(cfg)
        if meta.get("is_clip"):
            key = f"{rid}/clip-short"
            if key not in queue:
                cmd_clip(cfg, rid, polish=False)
                clip_count += 1
            continue
        if not meta["narrated"]:
            continue
        folder = cfg["paths"]["library"] / rid
        if not (folder / "beats.json").exists():
            analyse(cfg, rid)
        if cfg["stumbles"]["auto"] and not (folder / "stumbles.json").exists():
            stumbles(cfg, rid)
        ctx = build.open_rec(cfg, rid)
        if ctx.data:
            if f"{rid}/highlights" not in queue:
                build.highlights(ctx, log)
            build.shorts(ctx, None, log)
            vod_count += 1

    # Auto-compile recent clips if requested or enough fresh clips exist and none compiled today
    do_compile = getattr(args, "compile", False)
    comp_min = int(cfg.get("clips", {}).get("compilation_min", 3))
    comp_days = getattr(args, "days", None) or int(cfg.get("clips", {}).get("compilation_days", 7))
    today_prefix = f"compilations/compilation_{datetime.now():%Y-%m-%d}"
    queue_now = publish.load_queue(cfg)
    already_today = any(k.startswith(today_prefix) for k in queue_now)
    recent_clips = [m for m in publish.library(cfg)
                    if m.get("is_clip") and datetime.fromisoformat(m["start"]) >= datetime.now() - timedelta(days=comp_days)]
    extra_tx: dict[str, str] = {}
    if do_compile or (clip_count > 0 and len(recent_clips) >= comp_min and not already_today):
        comp = build.compile_clips(cfg, days=comp_days, log=log)
        if comp:
            extra_tx[comp["key"]] = comp.get("transcript", "")

    after_keys = set(publish.load_queue(cfg).keys())
    fresh_keys = sorted(after_keys - before_keys)
    if fresh_keys and polish_on:
        log(f"polishing YouTube copy for {len(fresh_keys)} new video(s)...")
        polish_keys(cfg, fresh_keys, extra_tx)

    if any(v["status"] == "staged" for v in publish.load_queue(cfg).values()):
        try:
            youtube.sync(cfg, log)
        except (youtube.YouTubeError, OSError) as exc:
            log(f"could not check YouTube: {exc}")
    publish.write_shelf(cfg)
    log(f"=== Autopilot done: {len(fresh_keys)} new video(s) ready in All Outbox ({clip_count} clip Shorts, {vod_count} VODs) ===")


AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac", ".opus"} | ingest.VIDEO_EXTS


def newest_take_file(cfg: dict, not_this: str) -> Path:
    folders = list(cfg["paths"]["sources"]) + [config.ROOT / "voice-inbox"]
    files = [p for d in folders if d.is_dir() for p in d.iterdir()
             if p.suffix.lower() in AUDIO_EXTS and str(p) != not_this]
    if not files:
        sys.exit("no file found in Inbox or voice-inbox")
    return max(files, key=lambda p: p.stat().st_mtime)


def say(cfg: dict, args) -> None:
    beat_id = next((t.upper() for t in args.target if re.fullmatch(r"[Bb]\d+", t)), None)
    name = next((t for t in args.target if not re.fullmatch(r"[Bb]\d+", t)), None)
    with_beats = [m["id"] for m in publish.library(cfg) if m["n_beats"]]
    if not with_beats:
        sys.exit("no recording has a beat list yet: run `cr auto` or `cr factory` first")
    rid = resolve(cfg, name) if name else with_beats[0]
    ctx = build.open_rec(cfg, rid)
    if not ctx.data:
        sys.exit(f"{rid} has no beat list: run `cr beats {rid}`")
    beats = {b["id"]: b for b in ctx.data["beats"]}
    if beat_id and beat_id not in beats:
        sys.exit(f"{rid} has no beat {beat_id}")
    index = {s["id"]: i for i, s in enumerate(ctx.sentences)}
    only = None
    if args.only:
        ids = [i.upper() for i in re.findall(r"[Ss]\d+", args.only)]
        if not ids or any(i not in index for i in ids):
            sys.exit("--only takes sentence ids from this recording, for example S201-S203")
        lo, hi = min(index[i] for i in ids), max(index[i] for i in ids)
        owner = next((x for x in ctx.data["beats"] if index[x["first"]] <= lo and hi <= index[x["last"]]), None)
        if not owner or (beat_id and owner["id"] != beat_id):
            sys.exit(f"{ctx.sentences[lo]['id']} to {ctx.sentences[hi]['id']} are not all inside one topic")
        beat_id, only = owner["id"], (lo, hi)
    voice_dir = ctx.folder / "voice"
    voice_dir.mkdir(exist_ok=True)
    wav = voice_dir / voice.take_name()
    stream = 0
    if args.file or args.last:
        src = Path(args.file) if args.file else newest_take_file(cfg, ctx.meta["source"])
        if not src.exists():
            sys.exit(f"not found: {src}")
        info = ff.probe(src)
        if info["n_audio"] < 1:
            sys.exit(f"{src.name} has no audio")
        stream = cfg["audio"]["mic_stream"] if info["n_audio"] >= 2 else 0
    else:
        src = wav.with_name(wav.stem + " raw.wav")
        try:
            voice.record(src, cfg["voice"]["device"])
        except RuntimeError as exc:
            sys.exit(str(exc))
    before, after = voice.tighten_take(src, stream, wav, cfg)
    log(f"take is {after:.0f}s of speech ({before - after:.0f}s of pauses removed)")
    take = voice.read_take(wav, cfg)
    if not take["sentences"]:
        sys.exit("no speech found in that take")
    if not beat_id:
        beat, score = voice.best_beat(take["sentences"], ctx.data["beats"], ctx.sentences)
        if beat is None:
            sys.exit(f"could not tell which topic this take belongs to (best overlap {score:.0%})")
        beat_id = beat["id"]
    b = beats[beat_id]
    timed = voice.sentence_times(ctx.sentences, ctx.words, ctx.spans)
    orig = timed[index[b["first"]]: index[b["last"]] + 1]
    if only:
        result = voice.plan_exact(orig, only[0] - index[b["first"]], only[1] - index[b["first"]],
                                  take["sentences"], str(wav), 0, take["gain"])
    else:
        by_words = voice.align(orig, take["sentences"])
        by_model = voice.model_align(orig, take["sentences"], cfg, log) if cfg["voice"]["model_align"] and _has_ai(cfg) else None
        matches = by_words if by_model is None else by_model
        whole = True if args.whole else False if args.patch else None
        result = voice.plan(orig, take["sentences"], matches, str(wav), 0, take["gain"], whole)
    if not result["pieces"]:
        sys.exit(f"nothing in that take matched {beat_id}")
    ctx.takes["pieces"] = voice.merge(ctx.pieces, result["pieces"])
    ctx.takes.setdefault("words", {})[str(wav)] = take["words"]
    ingest.save(ctx.folder, "takes.json", ctx.takes)
    if not args.no_render and "t" in b["marks"]:
        build.topics(build.open_rec(cfg, rid), beat_id, log)
    publish.write_shelf(cfg)


def takes(cfg: dict, args) -> None:
    rid = resolve(cfg, args.rec)
    ctx = build.open_rec(cfg, rid)
    if args.drop:
        if re.fullmatch(r"[Bb]\d+", args.drop):
            b = next((x for x in (ctx.data or {}).get("beats", []) if x["id"] == args.drop.upper()), None)
            if not b:
                sys.exit(f"{rid} has no beat {args.drop}")
            index = {s["id"]: i for i, s in enumerate(ctx.sentences)}
            lo, hi = index[b["first"]], index[b["last"]]
            keep = [p for p in ctx.pieces if not lo <= index.get(p["orig"][0], -1) <= hi]
        else:
            keep = [] if args.drop == "all" else [p for n, p in enumerate(ctx.pieces, 1) if str(n) != args.drop]
        ctx.takes["pieces"] = keep
        ingest.save(ctx.folder, "takes.json", ctx.takes)
        log(f"dropped {len(ctx.pieces) - len(keep)} piece(s)")
        return
    if not ctx.pieces:
        log(f"{rid}: no re-recorded narration")
    for n, p in enumerate(ctx.pieces, 1):
        log(f"{n:>3}  {beats_mod.clock(p['src_in'])}-{beats_mod.clock(p['src_out'])}  {Path(p['file']).name}")


def stage(cfg: dict, args) -> None:
    queue = publish.load_queue(cfg)
    if args.key:
        hits = [args.key] if args.key in queue else []
    else:
        hits = publish.find_items(queue, args.text or "")
    if not hits:
        sys.exit("no outbox item matches")
    if len(hits) > 1 and not args.all:
        sys.exit(f"{len(hits)} items match; add --all to stage every ready item:\n  "
                 + "\n  ".join(f"{queue[k]['title']}  [{queue[k]['status']}]" for k in hits[:20]))
    if len(hits) > 1:
        hits = [k for k in hits if queue[k]["status"] == "ready"]
        if not hits:
            log("nothing left to stage: every matching item is already staged, posted or set aside")
            return
    failed = 0
    for n, key in enumerate(hits, 1):
        if len(hits) > 1:
            log(f"[{n} of {len(hits)}]")
        try:
            youtube.stage(cfg, key, log, again=args.again)
        except youtube.YouTubeError as exc:
            failed += 1
            log(f"NOT staged: {queue[key]['title']}: {exc}")
            if exc.reason in ("quotaExceeded", "uploadLimitExceeded", "invalid_grant") or not youtube.status(cfg)["connected"]:
                break
    publish.write_shelf(cfg)
    if failed:
        sys.exit(1)


def yt(cfg: dict, args) -> None:
    try:
        if args.what == "login":
            log(f"connected to YouTube as {youtube.login(cfg, log)}")
        elif args.what == "logout":
            youtube.logout(cfg)
            log("signed out on this machine")
        elif args.what == "playlists":
            for pid, title in youtube.playlists(cfg):
                log(f"{pid}  {title}")
        elif args.what == "sync":
            youtube.sync(cfg, log)
            publish.write_shelf(cfg)
        else:
            st = youtube.status(cfg)
            log("YouTube: " + (f"connected as {st['channel']}; uploads go up as {st['privacy']}" if st["connected"]
                               else "client file found, not signed in: run `cr yt login`" if st["configured"]
                               else "not set up: click Connect YouTube in the app"))
    except youtube.YouTubeError as exc:
        sys.exit(str(exc))


def main() -> None:
    ap = argparse.ArgumentParser(prog="cr", description="Cutting Room — Streamer Edition")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ingest", help="add recordings & Twitch Clips to the library")
    p.add_argument("files", nargs="*")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("beats", help="group a VOD transcript into beats & Short candidates")
    p.add_argument("rec")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-model", action="store_true")
    p = sub.add_parser("feedback", help="narration feedback per beat")
    p.add_argument("rec")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-model", action="store_true")
    p.add_argument("--deep", action="store_true")
    p.add_argument("--beat")
    p = sub.add_parser("stumbles", help="false starts and repeats to cut out of narration")
    p.add_argument("rec")
    p.add_argument("--force", action="store_true")
    p.add_argument("--off", metavar="X004")
    p.add_argument("--on", metavar="X004")
    p = sub.add_parser("cut", help="render cuts into the outbox")
    p.add_argument("rec")
    p.add_argument("what", nargs="?", default="all", choices=["all", "archive", "highlights", "topics", "shorts"])
    p.add_argument("--only")
    p = sub.add_parser("clip", help="turn a Twitch Clip (<= 90s) straight into a vertical 9:16 Short")
    p.add_argument("rec")
    p.add_argument("--framing", default="", choices=["", "split_cam", "smart", "zoom", "fill", "letterbox"])
    p.add_argument("--no-polish", action="store_true")
    p = sub.add_parser("compile", help="stitch recent Twitch Clips into a 1080p60 compilation")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--title", default="")
    p.add_argument("--no-polish", action="store_true")
    p = sub.add_parser("factory", help="Autopilot: ingest all new VODs & Clips, render Highlights/Shorts/Clips, polish copy")
    p.add_argument("--compile", action="store_true", help="also build a Twitch Clip compilation")
    p.add_argument("--days", type=int, default=None)
    sub.add_parser("auto", help="ingest new recordings, analyse VODs, render archive")
    sub.add_parser("status", help="shelf and outbox summary")
    sub.add_parser("shelf", help="rewrite shelf.html")
    p = sub.add_parser("posted", help="mark an outbox item as posted")
    p.add_argument("text")
    p.add_argument("--undo", action="store_true")
    p = sub.add_parser("skip", help="set an outbox item aside")
    p.add_argument("text")
    p.add_argument("--undo", action="store_true")
    p.add_argument("--delete", action="store_true")
    p = sub.add_parser("ui", help="open Cutting Room in your browser")
    p.add_argument("--no-browser", action="store_true")
    p = sub.add_parser("proxy", help="make the preview copy for the player")
    p.add_argument("rec")
    p = sub.add_parser("say", help="re-record narration and swap it in")
    p.add_argument("target", nargs="*")
    p.add_argument("--file")
    p.add_argument("--last", action="store_true")
    p.add_argument("--whole", action="store_true")
    p.add_argument("--patch", action="store_true")
    p.add_argument("--only")
    p.add_argument("--no-render", action="store_true")
    p = sub.add_parser("takes", help="list or drop re-recorded narration")
    p.add_argument("rec")
    p.add_argument("--drop")
    p = sub.add_parser("stage", help="upload outbox items to YouTube as private drafts")
    p.add_argument("text", nargs="?")
    p.add_argument("--key")
    p.add_argument("--all", action="store_true")
    p.add_argument("--again", action="store_true")
    p = sub.add_parser("thumb", help="generate thumbnail.jpg for outbox items")
    p.add_argument("target", nargs="?")
    p.add_argument("--key")
    p.add_argument("--ai", action="store_true")
    p = sub.add_parser("copy", help="polish post.md title, description, and tags with Gemini")
    p.add_argument("target", nargs="?")
    p.add_argument("--key")
    p = sub.add_parser("direct", help="AI Director: curate & render one tight Highlights video + best standalone Shorts")
    p.add_argument("rec")
    p.add_argument("--ai-thumb", action="store_true")
    p = sub.add_parser("yt", help="YouTube connection: status | login | logout | playlists | sync")
    p.add_argument("what", nargs="?", default="status", choices=["status", "login", "logout", "playlists", "sync"])
    args = ap.parse_args()
    cfg = config.load()

    if args.cmd == "ingest":
        cmd_ingest(cfg, args)
        publish.write_shelf(cfg)
    elif args.cmd == "beats":
        analyse(cfg, resolve(cfg, args.rec), args.force, args.no_model)
        publish.write_shelf(cfg)
    elif args.cmd == "feedback":
        feedback(cfg, resolve(cfg, args.rec), args.force, args.no_model, deep=args.deep, beat=args.beat or "")
    elif args.cmd == "stumbles":
        stumbles(cfg, resolve(cfg, args.rec), args.force, args.off or args.on or "", on=not args.off)
    elif args.cmd == "cut":
        cut(cfg, resolve(cfg, args.rec), args.what, args.only)
    elif args.cmd == "clip":
        cmd_clip(cfg, resolve(cfg, args.rec), framing=args.framing, polish=not args.no_polish)
    elif args.cmd == "compile":
        cmd_compile(cfg, days=args.days, title=args.title, polish=not args.no_polish)
    elif args.cmd == "factory":
        cmd_factory(cfg, args)
    elif args.cmd == "auto":
        minimum = cfg["auto"]["archive_min_minutes"] * 60
        queue = publish.load_queue(cfg)
        for meta in cmd_ingest(cfg, args):
            if meta.get("archived") or meta.get("is_clip"):
                continue
            if not meta["narrated"]:
                continue
            folder = cfg["paths"]["library"] / meta["id"]
            if not (folder / "beats.json").exists():
                analyse(cfg, meta["id"])
            if cfg["stumbles"]["auto"] and not (folder / "stumbles.json").exists():
                stumbles(cfg, meta["id"])
            if cfg["feedback"]["auto"] and (folder / "beats.json").exists() and not (folder / "feedback.json").exists():
                feedback(cfg, meta["id"], show=False)
            if meta["duration"] >= minimum and f"{meta['id']}/archive" not in queue:
                cut(cfg, meta["id"], "archive")
        if any(v["status"] == "staged" for v in publish.load_queue(cfg).values()):
            try:
                youtube.sync(cfg, log)
            except (youtube.YouTubeError, OSError) as exc:
                log(f"could not check YouTube: {exc}")
        log(f"shelf: {publish.write_shelf(cfg)}")
    elif args.cmd == "status":
        log(publish.status_text(cfg))
    elif args.cmd == "shelf":
        log(str(publish.write_shelf(cfg)))
    elif args.cmd == "posted":
        hits = publish.mark_posted(cfg, args.text, not args.undo)
        log({0: "no outbox item matches"}.get(len(hits), ("marked: " if len(hits) == 1 else "ambiguous: ") + ", ".join(hits)))
        publish.write_shelf(cfg)
    elif args.cmd == "skip":
        try:
            hits = publish.mark_skipped(cfg, args.text, not args.undo)
            if len(hits) != 1:
                sys.exit("no outbox item matches" if not hits else "ambiguous:\n  " + "\n  ".join(hits))
            item = publish.load_queue(cfg)[hits[0]]
            if args.delete and not args.undo:
                publish.discard(cfg, hits[0])
        except ValueError as exc:
            sys.exit(str(exc))
        log(("brought back: " if args.undo else "set aside, files deleted: " if args.delete else "set aside: ") + item["title"])
        publish.write_shelf(cfg)
    elif args.cmd == "ui":
        from cuttingroom import ui
        ui.serve(not args.no_browser)
    elif args.cmd == "proxy":
        from cuttingroom import ui
        ui.make_proxy(cfg, resolve(cfg, args.rec), log)
    elif args.cmd == "say":
        say(cfg, args)
    elif args.cmd == "takes":
        takes(cfg, args)
    elif args.cmd == "stage":
        stage(cfg, args)
    elif args.cmd == "thumb":
        queue = publish.load_queue(cfg)
        keys = [args.key] if args.key and args.key in queue else (
            [k for k, v in queue.items() if v["rec"] == resolve(cfg, args.target or "latest") and v["kind"] != "short"]
            if args.target or not args.key else []
        )
        if not keys:
            sys.exit("no matching outbox item found (render cuts first)")
        for k in keys:
            it = queue[k]
            folder = Path(it["folder"])
            video = folder / it["video"]
            if not video.exists():
                log(f"skip {k}: video file missing")
                continue
            fields = publish.post_fields(folder)
            work = cfg["paths"]["library"] / it["rec"] / "work" / k.split("/")[-1]
            thumbs.make_thumbnail(video, folder / "thumbnail.jpg", fields["title"] or it["title"],
                                  fields["description"][:300], cfg, work, ai_enhance=args.ai, log=log)
    elif args.cmd == "copy":
        queue = publish.load_queue(cfg)
        if args.key:
            keys = [args.key] if args.key in queue else []
        else:
            hits = publish.find_items(queue, args.target or "")
            keys = hits or [k for k, v in queue.items() if v["rec"] == resolve(cfg, args.target or "latest")]
        if not keys:
            sys.exit("no matching outbox item found")
        polish_keys(cfg, keys)
    elif args.cmd == "direct":
        rid = resolve(cfg, args.rec)
        folder = cfg["paths"]["library"] / rid
        if not (folder / "beats.json").exists():
            analyse(cfg, rid)
        if cfg["stumbles"]["auto"] and not (folder / "stumbles.json").exists():
            stumbles(cfg, rid)
        director.direct(cfg, rid, ai_thumb=args.ai_thumb, log=log)
    elif args.cmd == "yt":
        yt(cfg, args)


if __name__ == "__main__":
    main()
