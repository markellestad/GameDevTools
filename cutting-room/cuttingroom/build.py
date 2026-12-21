"""Cuts: turn recordings and Twitch Clips into finished YouTube videos & vertical Shorts.

  archive      the whole session with dead air removed + chapters
  highlights   marked beats (k) in curated order + chapters + thumbnail
  topic        one video per beat marked t + title overlay + thumbnail
  short        vertical 1080x1920 Short (supports facecam split_cam, smart, zoom, fill, letterbox + karaoke captions)
  clip_short   one-step Twitch Clip (<= 90s) -> vertical Short with karaoke captions
  compilation  stitch multiple recent Twitch Clips into a single 1080p60 Weekly Compilation with chapters + thumbnail
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import beats as beats_mod
from . import edl, publish, render, thumbs
from . import stumbles as stumbles_mod
from .ingest import load, slug


@dataclass
class Ctx:
    cfg: dict
    meta: dict
    folder: Path
    words: list
    sentences: list
    spans: list
    data: dict | None
    takes: dict
    stumbles: dict | None = None
    trims: list[str] | None = None

    @property
    def fps(self) -> float:
        return self.cfg["render"]["fps"]

    @property
    def pieces(self) -> list:
        return self.takes.get("pieces", [])

    @property
    def trimmed_ids(self) -> set[str]:
        return set(self.trims or ())

    def trim_ranges(self) -> list[tuple[float, float]]:
        tids = self.trimmed_ids
        if not tids or not self.sentences:
            return []
        runs: list[tuple[int, int]] = []
        i, n = 0, len(self.sentences)
        while i < n:
            if self.sentences[i]["id"] not in tids:
                i += 1
                continue
            j = i
            while j + 1 < n and self.sentences[j + 1]["id"] in tids:
                j += 1
            runs.append((i, j))
            i = j + 1
        out: list[tuple[float, float]] = []
        for i0, i1 in runs:
            s0, s1 = self.sentences[i0], self.sentences[i1]
            lead = 0.25 if i0 == 0 else min(0.25, max(float(s0["start"]) - float(self.sentences[i0 - 1]["end"]), 0.0) * 0.5)
            tail = 0.25 if i1 + 1 == n else min(0.25, max(float(self.sentences[i1 + 1]["start"]) - float(s1["end"]), 0.0) * 0.5)
            a = max(float(s0["start"]) - max(lead, 0.04), 0.0)
            b = float(s1["end"]) + max(tail, 0.04)
            if i0 > 0:
                a = max(a, float(self.sentences[i0 - 1]["end"]) + 0.01)
            if i1 + 1 < n:
                b = min(b, float(self.sentences[i1 + 1]["start"]) - 0.01)
            if b > a and not any(p["src_in"] < b and a < p["src_out"] for p in self.pieces):
                out.append((round(a, 3), round(b, 3)))
        return out

    @property
    def cuts(self) -> list:
        return stumbles_mod.active(self.stumbles, self.pieces, self.cfg) + self.trim_ranges()

    def skip_word_indices(self) -> set[int]:
        live = set(stumbles_mod.active(self.stumbles, self.pieces, self.cfg))
        skip = {k for c in (self.stumbles or {}).get("cuts", []) if (c["start"], c["end"]) in live
                for k in range(c["i0"], c["i1"] + 1)}
        tids = self.trimmed_ids
        for s in self.sentences:
            if s["id"] in tids:
                skip.update(range(s["i0"], s["i1"] + 1))
        return skip

    def cues(self, segs: list, **kw) -> list:
        return edl.caption_cues(edl.snap_words(self.words, self.spans), segs, self.fps,
                                take_words=self.takes.get("words", {}), skip=self.skip_word_indices(), **kw)

    @property
    def date(self) -> str:
        return datetime.fromisoformat(self.meta["start"]).strftime("%Y-%m-%d")

    @property
    def nice_date(self) -> str:
        d = datetime.fromisoformat(self.meta["start"])
        return f"{d:%b} {d.day}, {d.year}"


def open_rec(cfg: dict, rid: str) -> Ctx:
    folder = cfg["paths"]["library"] / rid
    meta = load(folder, "meta.json")
    if meta is None:
        raise SystemExit(f"no such recording in the library: {rid}")
    data = load(folder, "beats.json")
    review = folder / "beats.txt"
    if data and review.exists():
        data = beats_mod.apply_review(data, review.read_text(encoding="utf-8"))
    trims_data = load(folder, "trims.json") or {}
    return Ctx(cfg, meta, folder, load(folder, "words.json") or [], load(folder, "sentences.json") or [],
               load(folder, "spans.json") or [], data, load(folder, "takes.json") or {"pieces": [], "words": {}},
               load(folder, "stumbles.json"), trims_data.get("sentences", []))


def _channel_suffix(cfg: dict) -> str:
    name = str(cfg.get("channel", {}).get("name", "")).strip()
    return f" | {name}" if name and name.lower() != "my channel" else ""


def _caption_margin_v(mode: str, cfg: dict) -> int:
    if mode == "split_cam":
        split = min(max(float(cfg.get("shorts", {}).get("facecam_split", 0.34)), 0.22), 0.48)
        # Position karaoke captions cleanly right below the facecam/gameplay seam.
        return int(round(1920 * split)) + 28
    return 1320


def _finish(ctx: Ctx, name: str, *, kind: str, title: str, summary: str, segs: list,
            chapters: list | None = None, vfilter: str | None = None, prepare=None,
            captions: bool = True, notes: list[str] | None = None, log=print) -> dict:
    if not segs:
        log(f"  [{name}] nothing to render")
        return {}
    if publish.load_queue(ctx.cfg).get(f"{ctx.meta['id']}/{name}", {}).get("status") == "skipped":
        log(f"  [{name}] set aside as not to be posted, so not rendered")
        return {}
    out_dir = ctx.cfg["paths"]["outbox"] / ctx.meta["id"] / name
    work = ctx.folder / "work" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.mp4"):
        old.unlink()
    if prepare:
        prepare(work)
    video = out_dir / f"{ctx.date} {publish.safe_name(title)}.mp4"
    paths = render.render_segments(ctx.meta, segs, ctx.cfg, ctx.folder, log)
    bed = render.game_bed(ctx.meta, segs, ctx.cfg, ctx.folder, work, log)
    render.join(paths, video, ctx.cfg, work, vfilter, bed)
    if bed:
        bed.unlink(missing_ok=True)
    if captions:
        publish.write_srt(ctx.cues(segs), out_dir / "captions.srt")
    facts = render.check(video)
    if kind != "short" and ctx.cfg.get("thumbnails", {}).get("auto", True) and not (out_dir / "thumbnail.jpg").exists():
        try:
            thumbs.make_thumbnail(video, out_dir / "thumbnail.jpg", title, summary, ctx.cfg, work,
                                  ai_enhance=bool(ctx.cfg.get("thumbnails", {}).get("ai_enhance", False)), log=log)
        except Exception as exc:
            log(f"  [{name}] thumbnail skipped: {exc}")
    publish.write_post(out_dir, ctx.cfg, kind=kind, title=title, summary=summary, video=video,
                       facts=facts, chapters=chapters or [], source=ctx.meta["name"], notes=notes or [])
    publish.register(ctx.cfg, f"{ctx.meta['id']}/{name}", kind=kind, rec=ctx.meta["id"], title=title,
                     folder=out_dir, video=video, seconds=facts["seconds"])
    (work / "edl.json").write_text(json.dumps(
        [[s.src_in, s.src_out, s.speed, s.voice] for s in segs]), encoding="utf-8")
    log(f"  [{name}] {beats_mod.span_len(facts['seconds'])}, {facts['lufs']} LUFS, "
        f"decode errors {facts['decode_errors']} -> {video}")
    return facts


def archive(ctx: Ctx, log=print) -> dict:
    if not ctx.spans:
        log("  [archive] no speech found: nothing to tighten")
        return {}
    segs = edl.tighten(ctx.spans, ctx.spans[0][0], ctx.spans[-1][1], ctx.cfg["tighten"], ctx.fps)
    if ctx.cfg["stumbles"]["archive"] and ctx.cuts:
        segs = edl.cut_out(segs, ctx.cuts, ctx.fps)
    if ctx.cfg.get("voice", {}).get("archive") and ctx.pieces:
        v = ctx.cfg["voice"]
        segs = edl.apply_takes(segs, ctx.pieces, ctx.fps, v["slowest"], v["fastest"])
    marks = []
    if ctx.data:
        for b in ctx.data["beats"]:
            t0, _ = beats_mod.window(ctx.sentences, b["first"], b["last"])
            marks.append((edl.map_time(segs, ctx.fps, t0), b["title"]))
    chapters = edl.chapters(marks, edl.total(segs, ctx.fps))
    title = f"Full Stream VOD, {ctx.nice_date}{_channel_suffix(ctx.cfg)}"
    summary = (ctx.data or {}).get("summary", "") or ctx.meta.get("summary", "")
    return _finish(ctx, "archive", kind="archive", title=title, summary=summary, segs=segs,
                   chapters=chapters, log=log)


def highlights(ctx: Ctx, log=print) -> dict:
    if not ctx.data:
        return {}
    by_id = {b["id"]: b for b in ctx.data["beats"]}
    order = ctx.data.get("order") or list(by_id)
    segs, marks = [], []
    for bid in order:
        b = by_id[bid]
        if "k" not in b["marks"]:
            continue
        marks.append((edl.total(segs, ctx.fps), b["title"]))
        segs += beats_mod.beat_segs(b, ctx.sentences, ctx.spans, ctx.cfg, from_start_at=True,
                                    pieces=ctx.pieces, cuts=ctx.cuts)
    if not segs:
        log("  [highlights] no beat is marked k")
        return {}
    title = f"Stream Highlights, {ctx.nice_date}{_channel_suffix(ctx.cfg)}"
    return _finish(ctx, "highlights", kind="highlights", title=title,
                   summary=ctx.data.get("summary", ""), segs=segs,
                   chapters=edl.chapters(marks, edl.total(segs, ctx.fps)), log=log)


def _fonts(ctx: Ctx, work: Path) -> None:
    font = Path(ctx.cfg["copy"]["title_font_file"]) if ctx.cfg["copy"].get("title_font_file") else None
    if font and font.is_file():
        (work / "fonts").mkdir(exist_ok=True)
        shutil.copy2(font, work / "fonts" / font.name)


def topics(ctx: Ctx, only: str | None = None, log=print) -> list[dict]:
    done = []
    for b in (ctx.data or {}).get("beats", []):
        if "t" not in b["marks"] or (only and b["id"] != only):
            continue
        segs = beats_mod.beat_segs(b, ctx.sentences, ctx.spans, ctx.cfg, from_start_at=True, pieces=ctx.pieces,
                                   cuts=ctx.cuts)

        def prepare(work: Path, b=b) -> None:
            _fonts(ctx, work)
            publish.title_ass(b["title"], ctx.cfg["copy"].get("title_font", "Arial"), work / "title.ass")

        done.append(_finish(ctx, f"topic-{b['id']}-{slug(b['title'])[:40]}", kind="topic",
                            title=f"{b['title']}{_channel_suffix(ctx.cfg)}", summary=b["summary"],
                            segs=segs, vfilter="ass=title.ass:fontsdir=fonts", prepare=prepare, log=log))
    return done


def fit_short_span(short: dict, sentences: list[dict], spans: list, cfg: dict,
                   pieces: list | None = None, cuts: list | None = None) -> tuple[dict, list]:
    limit = float(cfg["shorts"]["max_seconds"])
    fps = cfg["render"]["fps"]
    segs = beats_mod.short_segs(short, sentences, spans, cfg, pieces=pieces, cuts=cuts)
    if edl.total(segs, fps) <= limit + 1.5:
        return short, segs
    index = {s["id"]: i for i, s in enumerate(sentences)}
    lo, hi = index[short["first"]], index[short["last"]]
    best_pair: tuple[dict, list, float] | None = None
    for i in range(lo, hi + 1):
        for j in range(i, hi + 1):
            cand = {**short, "first": sentences[i]["id"], "last": sentences[j]["id"]}
            c_segs = beats_mod.short_segs(cand, sentences, spans, cfg, pieces=pieces, cuts=cuts)
            dur = edl.total(c_segs, fps)
            if 8.0 <= dur <= limit:
                if best_pair is None or dur > best_pair[2]:
                    best_pair = (cand, c_segs, dur)
    return (best_pair[0], best_pair[1]) if best_pair is not None else (short, segs)


def shorts(ctx: Ctx, only: str | None = None, log=print) -> list[dict]:
    done = []
    limit = ctx.cfg["shorts"]["max_seconds"]
    for s in (ctx.data or {}).get("shorts", []):
        if s["mark"] != "s" or (only and s["id"] != only):
            continue
        fitted, segs = fit_short_span(s, ctx.sentences, ctx.spans, ctx.cfg, pieces=ctx.pieces, cuts=ctx.cuts)
        length = edl.total(segs, ctx.fps)
        notes = []
        if fitted["first"] != s["first"] or fitted["last"] != s["last"]:
            notes.append(f"Auto-trimmed to {fitted['first']}..{fitted['last']} ({length:.0f}s).")
        hook = s["hook"] or f"Short {s['id']}"
        name = f"short-{s['id']}-{slug(hook)[:40]}"
        work = ctx.folder / "work" / name
        work.mkdir(parents=True, exist_ok=True)
        t0, t1 = beats_mod.window(ctx.sentences, fitted["first"], fitted["last"])
        framing_override = s.get("framing", "")
        if framing_override in ("split_cam", "fill", "zoom", "letterbox"):
            mode, fx = framing_override, float(s.get("focus_x", 0.5))
        else:
            mode, fx = thumbs.choose_short_framing(Path(ctx.meta["source"]), t0, t1, ctx.cfg, work, log=log)
        vfilter = thumbs.short_vfilter(mode, fx, "captions.ass", cfg=ctx.cfg)
        margin_v = _caption_margin_v(mode, ctx.cfg)
        notes.append(f"Vertical framing: {mode} (focus_x={fx:.2f}), gold word-highlight captions.")

        def prepare(work_dir: Path, segs=segs, mv=margin_v) -> None:
            groups = publish.word_groups_for_shorts(
                edl.snap_words(ctx.words, ctx.spans), segs, ctx.fps,
                take_words=ctx.takes.get("words", {}), skip=ctx.skip_word_indices(),
                max_words=3, max_chars=20, max_dur=2.0,
            )
            publish.captions_ass_karaoke(groups, work_dir / "captions.ass", margin_v=mv)

        done.append(_finish(ctx, name, kind="short",
                            title=f"{hook} #shorts", summary=hook, segs=segs,
                            vfilter=vfilter, prepare=prepare, captions=False, notes=notes, log=log))
    return done


# ------------------------------------------------------------------ Twitch Clips -> Shorts Factory & Compilation

def clip_short(ctx: Ctx, framing: str = "", log=print) -> dict:
    """Turn a short Twitch Clip (<= 90s) straight into a vertical 1080x1920 Short with karaoke captions."""
    dur = float(ctx.meta.get("duration", 0.0))
    if dur <= 1.0:
        return {}
    limit = float(ctx.cfg["shorts"]["max_seconds"])
    if ctx.spans:
        segs = edl.tighten(ctx.spans, 0.0, dur, ctx.cfg["tighten"], ctx.fps, speedup=False, keep_gap=0.6)
        if ctx.cuts:
            segs = edl.cut_out(segs, ctx.cuts, ctx.fps)
    else:
        segs = [edl.Seg(0.0, min(dur, limit))]
    # Trim tail if over max_seconds
    kept: list[edl.Seg] = []
    acc = 0.0
    for sg in segs:
        if acc >= limit:
            break
        d = sg.out_dur(ctx.fps)
        if acc + d > limit:
            sg = edl.Seg(sg.src_in, edl.snap(sg.src_in + (limit - acc) * sg.speed, ctx.fps), sg.speed, sg.voice)
        if sg.frames(ctx.fps) >= 2:
            kept.append(sg)
            acc += sg.out_dur(ctx.fps)
    segs = kept or [edl.Seg(0.0, min(dur, limit))]
    name = "clip-short"
    work = ctx.folder / "work" / name
    work.mkdir(parents=True, exist_ok=True)
    if framing in ("split_cam", "fill", "zoom", "letterbox"):
        mode, fx = framing, 0.5
    else:
        mode, fx = thumbs.choose_short_framing(Path(ctx.meta["source"]), 0.0, dur, ctx.cfg, work, log=log)
    vfilter = thumbs.short_vfilter(mode, fx, "captions.ass", cfg=ctx.cfg)
    margin_v = _caption_margin_v(mode, ctx.cfg)

    def prepare(work_dir: Path, segs=segs, mv=margin_v) -> None:
        groups = publish.word_groups_for_shorts(
            edl.snap_words(ctx.words, ctx.spans) if ctx.spans else ctx.words, segs, ctx.fps,
            skip=ctx.skip_word_indices(), max_words=3, max_chars=20, max_dur=2.0,
        )
        publish.captions_ass_karaoke(groups, work_dir / "captions.ass", margin_v=mv)

    clean_stem = Path(ctx.meta["name"]).stem.replace("_", " ").replace("-", " ").strip()
    title = f"{clean_stem[:55]} #shorts"
    summary = " ".join(s["text"] for s in ctx.sentences[:3])[:220] or clean_stem
    return _finish(ctx, name, kind="short", title=title, summary=summary, segs=segs,
                   vfilter=vfilter, prepare=prepare, captions=False,
                   notes=[f"Twitch Clip Short ({mode}, focus_x={fx:.2f})."], log=log)


def compile_clips(cfg: dict, rids: list[str] | None = None, days: int | None = None,
                  title: str = "", log=print) -> dict:
    """Stitch multiple Twitch Clips into a single 1080p60 compilation video with chapters + thumbnail."""
    lib = publish.library(cfg)
    if rids:
        picked = [m for m in lib if m["id"] in set(rids)]
    else:
        cutoff = datetime.now() - timedelta(days=days or int(cfg.get("clips", {}).get("compilation_days", 7)))
        picked = [m for m in lib if m.get("is_clip") and datetime.fromisoformat(m["start"]) >= cutoff]
    picked.sort(key=lambda m: m["start"])
    if len(picked) < 2:
        log(f"  [compile] need at least 2 clips (found {len(picked)})")
        return {}
    comp_id = f"compilation_{datetime.now():%Y-%m-%d_%H-%M}"
    out_dir = cfg["paths"]["outbox"] / "compilations" / comp_id
    work = cfg["paths"]["library"] / "_compilations" / comp_id
    out_dir.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    all_paths: list[Path] = []
    marks: list[tuple[float, str]] = []
    all_cues: list[tuple[float, float, str]] = []
    offset = 0.0
    fps = cfg["render"]["fps"]
    transcript_parts: list[str] = []
    for m in picked:
        ctx = open_rec(cfg, m["id"])
        dur = float(ctx.meta.get("duration", 0.0))
        if dur <= 1.0 or not Path(ctx.meta["source"]).exists():
            continue
        segs = (edl.tighten(ctx.spans, 0.0, dur, cfg["tighten"], fps, speedup=False, keep_gap=0.8)
                if ctx.spans else [edl.Seg(0.0, dur)])
        if not segs:
            segs = [edl.Seg(0.0, dur)]
        seg_paths = render.render_segments(ctx.meta, segs, cfg, ctx.folder, log)
        label = Path(ctx.meta["name"]).stem.replace("_", " ").replace("-", " ").strip()[:50]
        marks.append((offset, label))
        for a, b, txt in ctx.cues(segs):
            all_cues.append((a + offset, b + offset, txt))
        transcript_parts.append(f"{label}: " + " ".join(s["text"] for s in ctx.sentences[:4]))
        all_paths.extend(seg_paths)
        offset += edl.total(segs, fps)
    if not all_paths:
        log("  [compile] no playable clips found")
        return {}
    final_title = title.strip() or f"Best Stream Clips, {datetime.now():%b %d, %Y}{_channel_suffix(cfg)}"
    video = out_dir / f"{datetime.now():%Y-%m-%d} {publish.safe_name(final_title)}.mp4"
    render.join(all_paths, video, cfg, work)
    if all_cues:
        publish.write_srt(all_cues, out_dir / "captions.srt")
    facts = render.check(video)
    chapters = edl.chapters(marks, facts["seconds"])
    summary = f"Compilation of {len(marks)} stream highlights and Twitch clips."
    if cfg.get("thumbnails", {}).get("auto", True):
        try:
            thumbs.make_thumbnail(video, out_dir / "thumbnail.jpg", final_title, summary, cfg, work,
                                  ai_enhance=bool(cfg.get("thumbnails", {}).get("ai_enhance", False)), log=log)
        except Exception as exc:
            log(f"  [compile] thumbnail skipped: {exc}")
    publish.write_post(out_dir, cfg, kind="compilation", title=final_title, summary=summary, video=video,
                       facts=facts, chapters=chapters, source=f"{len(marks)} clips", notes=[])
    key = f"compilations/{comp_id}"
    publish.register(cfg, key, kind="compilation", rec="compilations", title=final_title,
                     folder=out_dir, video=video, seconds=facts["seconds"])
    publish.write_shelf(cfg)
    log(f"  [compile] {len(marks)} clips -> {beats_mod.span_len(facts['seconds'])}, {facts['lufs']} LUFS -> {video}")
    return {"key": key, "folder": str(out_dir), "facts": facts, "transcript": "\n".join(transcript_parts)}
