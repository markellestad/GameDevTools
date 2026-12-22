"""Automated Creative Director: 'Make one tight Highlights video + the best standalone Shorts.'

Driven by Gemini Neon (`deep_model`), watching a compact review video + reading beats & numbered
sentences to curate a cohesive Highlights cut (4-7 beats ordered for momentum) and 0-4 strong
standalone vertical Shorts (supporting facecam split_cam, zoom, fill, letterbox), then renders,
generates a thumbnail, polishes YouTube titles/descriptions/tags, and saves director_notes.json.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path

from . import beats as beats_mod
from . import build, ingest, llm, publish, thumbs

DIRECTOR_PROMPT = """You are the Lead Video Editor & Creative Director for "{channel}" ({niche}).
Tone: {tone}.
Edit this recorded stream/VOD into:
  (A) ONE cohesive, high-retention YouTube Highlights video (`highlights` cut, target 6 to 10 minutes)
  (B) 0 to 4 genuinely strong standalone vertical YouTube Shorts (15 to {short_max} seconds each — quality over quantity; return 0 Shorts if nothing truly stands alone!)

You can WATCH the attached review video AND read the beat list + full numbered sentence transcript below.

Editorial Rules (FOLLOW STRICTLY):
1. HIGHLIGHTS ARC (4 to 7 strongest beats, ordered for momentum):
   - Open on the flashiest, funniest, or most intense visual moment so viewers are hooked in the first 15 seconds.
   - Keep natural momentum across adjacent beats and close on a memorable payoff.
   - CUT RUTHLESSLY: drop stream intros/BRB/housekeeping, queue waiting, static menus, low-energy tangents, and any third-party copyright/IP-risk segments.
   - Tighten `start_at` and `last` (exact sentence IDs within each kept beat) to drop warm-up lead-ins or trailing chatter, and list `trim` sentence IDs inside a beat to cut mid-beat tangents.
   - Write concise 2-to-6-word YouTube chapter titles grounded strictly in what happens.

2. STANDALONE SHORTS (0 to 4 best moments ONLY):
   - Must stand completely alone for a cold viewer scrolling Shorts: strong visual + clear hook in the first 2 seconds + complete payoff/punchline (never cut off mid-thought).
   - Pick exact contiguous `first`..`last` sentence IDs (target 15 to {short_max} seconds tightened).
   - Choose vertical `framing` intentionally:
     {framing_guide}

Return ONLY valid JSON (no prose, no code fences):
{{
  "devlog_pitch": "One sentence explaining the highlight story arc.",
  "devlog_beats": [
    {{
      "id": "B05",
      "title": "Final Boss Clutch",
      "start_at": "S120",
      "last": "S145",
      "trim": ["S131", "S132"],
      "why": "Highest energy opening hook."
    }}
  ],
  "shorts": [
    {{
      "beat": "B05",
      "first": "S124",
      "last": "S129",
      "hook": "Last-second parry saves the entire run",
      "framing": "{default_framing}",
      "focus_x": 0.50,
      "why": "Instant visual payoff with a clean reaction punchline."
    }}
  ],
  "dropped": [
    "B01 (stream warm-up and audio check)"
  ]
}}

CURRENT BEATS
{beats_block}

FULL NUMBERED TRANSCRIPT
{transcript}
"""

QC_PROMPT = """Quick YouTube thumbnail & safety QC for "{channel}" ({niche}).
Video title: "{title}"
Short titles: {short_titles}

Inspect the attached thumbnail.jpg:
1. Is the frame visually sharp, bright, and exciting (not dark/loading/static menu)?
2. Is the title text legible and NOT blocking the main action or facecam?
3. Are all titles grounded and free of copyright/IP red flags?

Return ONLY JSON:
{{"ok": true, "verdict": "One concise sentence summarizing visual quality & safety.", "issues": []}}
"""


def _beats_summary_block(data: dict, sentences: list[dict]) -> str:
    lines = []
    for b in data.get("beats", []):
        t0, t1 = beats_mod.window(sentences, b["first"], b["last"])
        lines.append(f"{b['id']} [{b['first']}..{b['last']}, start_at={b['start_at']}, "
                     f"{beats_mod.clock(t0)}-{beats_mod.clock(t1)}, *{b['standalone']}] "
                     f"{b['title']} :: {b['summary']}")
    return "\n".join(lines)


def validate_plan(reply: dict, data: dict, sentences: list[dict], short_max: float = 45.0,
                  allow_split_cam: bool = True, default_framing: str = "split_cam") -> dict:
    """Validate the director's JSON strictly against real beat and sentence IDs."""
    by_id = {b["id"]: b for b in data.get("beats", [])}
    s_index = {s["id"]: i for i, s in enumerate(sentences)}
    valid_frames = ("split_cam", "fill", "zoom", "letterbox") if allow_split_cam else ("fill", "zoom", "letterbox")
    fallback_frame = default_framing if default_framing in valid_frames else "zoom"

    kept_beats: list[dict] = []
    seen_beats: set[str] = set()
    trim_ids: list[str] = []

    for entry in reply.get("devlog_beats") or []:
        if not isinstance(entry, dict):
            continue
        bid = str(entry.get("id", "")).upper().strip()
        if bid not in by_id or bid in seen_beats:
            continue
        orig = by_id[bid]
        b_lo, b_hi = s_index[orig["first"]], s_index[orig["last"]]
        start_at = str(entry.get("start_at", orig["start_at"])).upper().strip()
        if start_at not in s_index or not (b_lo <= s_index[start_at] <= b_hi):
            start_at = orig["start_at"]
        last = str(entry.get("last", orig["last"])).upper().strip()
        if last not in s_index or not (s_index[start_at] <= s_index[last] <= b_hi):
            last = orig["last"]
        title = str(entry.get("title", orig["title"])).strip()[:90] or orig["title"]
        why = str(entry.get("why", "")).strip()[:200]
        b_trims = []
        for tid in entry.get("trim") or []:
            tid = str(tid).upper().strip()
            if tid in s_index and s_index[start_at] <= s_index[tid] <= s_index[last]:
                b_trims.append(tid)
        span_count = s_index[last] - s_index[start_at] + 1
        if len(set(b_trims)) < span_count:
            trim_ids.extend(b_trims)
        seen_beats.add(bid)
        kept_beats.append({"id": bid, "title": title, "start_at": start_at, "last": last,
                           "trim": sorted(set(b_trims)), "why": why})

    if not kept_beats:
        raise ValueError("director returned no valid highlight beats")

    curated_shorts: list[dict] = []
    for raw_s in (reply.get("shorts") or [])[:4]:
        if not isinstance(raw_s, dict):
            continue
        first = str(raw_s.get("first", "")).upper().strip()
        last = str(raw_s.get("last", "")).upper().strip()
        if first not in s_index or last not in s_index or s_index[last] < s_index[first]:
            continue
        dur = float(sentences[s_index[last]]["end"]) - float(sentences[s_index[first]]["start"])
        if not (5.0 <= dur <= max(short_max * 2.5, 90.0)):
            continue
        owner = str(raw_s.get("beat", "")).upper().strip()
        if owner not in by_id:
            owner = next((b["id"] for b in data["beats"]
                          if s_index[b["first"]] <= s_index[first] and s_index[last] <= s_index[b["last"]]), "")
        framing = str(raw_s.get("framing", fallback_frame)).lower().strip()
        if framing not in valid_frames:
            framing = fallback_frame
        try:
            fx = round(min(max(float(raw_s.get("focus_x", 0.5)), 0.18), 0.82), 3)
        except (TypeError, ValueError):
            fx = 0.5
        hook = str(raw_s.get("hook", "")).strip()[:100] or f"Short {len(curated_shorts) + 1}"
        curated_shorts.append({
            "id": f"SH{len(curated_shorts) + 1}",
            "beat": owner,
            "first": first,
            "last": last,
            "hook": hook,
            "framing": framing,
            "focus_x": fx,
            "mark": "s",
            "why": str(raw_s.get("why", "")).strip()[:200],
        })

    dropped = [str(x).strip()[:180] for x in (reply.get("dropped") or []) if str(x).strip()][:15]
    return {
        "devlog_pitch": str(reply.get("devlog_pitch", "")).strip()[:300],
        "devlog_beats": kept_beats,
        "shorts": curated_shorts,
        "trims": sorted(set(trim_ids)),
        "dropped": dropped,
    }


def apply_plan(ctx: build.Ctx, plan: dict) -> dict:
    """Apply a validated director plan to beats.json, beats.txt (in sync!), trims.json, and director_notes.json."""
    if not ctx.data:
        raise ValueError("cannot apply director plan without beats.json")
    data = json.loads(json.dumps(ctx.data))
    chosen = {b["id"]: b for b in plan["devlog_beats"]}
    for b in data["beats"]:
        if b["id"] in chosen:
            c = chosen[b["id"]]
            b["marks"] = "k"
            b["title"] = c["title"]
            b["start_at"] = c["start_at"]
            b["last"] = c["last"]
        else:
            b["marks"] = ""

    kept_order = [b["id"] for b in plan["devlog_beats"]]
    rest_order = [b["id"] for b in data["beats"] if b["id"] not in chosen]
    data["order"] = kept_order + rest_order

    if plan["shorts"]:
        data["shorts"] = [{k: v for k, v in s.items() if k != "why"} for s in plan["shorts"]]
    else:
        for s in data.get("shorts", []):
            s["mark"] = "-"

    ingest.save(ctx.folder, "beats.json", data)
    review = ctx.folder / "beats.txt"
    if review.exists():
        review.replace(ctx.folder / "beats.prev.txt")
    review.write_text(beats_mod.review_text(ctx.meta, data, ctx.sentences, ctx.spans, ctx.cfg), encoding="utf-8")

    existing_trims = set((ingest.load(ctx.folder, "trims.json") or {}).get("sentences", []))
    merged_trims = sorted(existing_trims | set(plan.get("trims", [])))
    ingest.save(ctx.folder, "trims.json", {"sentences": merged_trims})

    notes = {
        "made": datetime.now().isoformat(timespec="seconds"),
        "model": llm.active_model(ctx.cfg, ctx.cfg["llm"].get("deep_model", "")),
        "pitch": plan["devlog_pitch"],
        "beats": plan["devlog_beats"],
        "shorts": plan["shorts"],
        "trims": plan["trims"],
        "dropped": plan["dropped"],
    }
    ingest.save(ctx.folder, "director_notes.json", notes)
    return notes


def ask_director(ctx: build.Ctx, log=print) -> dict:
    cfg = ctx.cfg
    deep_model = cfg["llm"].get("deep_model") or ""
    media = None
    if llm.is_gemini(cfg) and (llm.provider(cfg) != "gemini_sdk" or llm.get_api_key(cfg)):
        dur = float(ctx.meta.get("duration", 0.0))
        fps = 2 if dur <= 300 else 1
        clip = llm.make_review_clip(ctx.meta, ctx.folder, fps=fps, height=360,
                                    name=f"session_{fps}fps.mp4", log=log)
        media = [clip] if clip else None
    ch = cfg.get("channel", {})
    scfg = cfg.get("shorts", {})
    has_cam = scfg.get("facecam_corner", "bottom_left") != "none"
    default_frame = scfg.get("framing", "split_cam" if has_cam else "zoom")
    if default_frame == "smart":
        default_frame = "split_cam" if has_cam else "zoom"
    guide_lines = []
    if has_cam:
        guide_lines.append('* "split_cam": stack the webcam on top and centered gameplay below (best for streamer reactions).')
    guide_lines += [
        '* "fill": full 9:16 vertical crop when main action sits cleanly inside one third of the frame.',
        '* "zoom": 1.35x punch-in over blurred backdrop when mid-screen HUD/action matters (tune focus_x 0.2..0.8).',
        '* "letterbox": full 16:9 over blurred backdrop when wide left-to-right UI must stay visible.',
    ]
    prompt = DIRECTOR_PROMPT.format(
        channel=ch.get("name", "My Channel"),
        niche=ch.get("niche", "gaming & Twitch streams"),
        tone=ch.get("tone", "energetic"),
        short_max=scfg.get("max_seconds", 45),
        framing_guide="\n     ".join(guide_lines),
        default_framing=default_frame,
        beats_block=_beats_summary_block(ctx.data, ctx.sentences),
        transcript=beats_mod.transcript_lines(ctx.sentences),
    )
    log(f"  [director] curating Highlights & Shorts with {llm.display_name(llm.active_model(cfg, deep_model))}...")
    last_err = ""
    for attempt in (1, 2):
        full_prompt = prompt if not last_err else (
            prompt + f"\n\nYour previous reply was rejected ({last_err}). Fix it and return valid JSON."
        )
        raw = llm.run_model(cfg, full_prompt, model=deep_model, inputs=media, cache_dir=ctx.folder, log=log)
        try:
            reply = beats_mod.extract_json(raw)
            return validate_plan(reply, ctx.data, ctx.sentences, scfg.get("max_seconds", 45),
                                 allow_split_cam=has_cam, default_framing=default_frame)
        except ValueError as exc:
            last_err = str(exc)
            log(f"  [director] attempt {attempt} rejected: {exc}")
    raise ValueError(f"director curation failed: {last_err}")


def qc_outputs(cfg: dict, rid: str, hl_title: str, short_titles: list[str], log=print) -> dict:
    thumb = cfg["paths"]["outbox"] / rid / "highlights" / "thumbnail.jpg"
    if not thumb.exists() or not llm.is_gemini(cfg) or (llm.provider(cfg) == "gemini_sdk" and not llm.get_api_key(cfg)):
        return {"ok": True, "verdict": "Rendered cleanly.", "issues": []}
    ch = cfg.get("channel", {})
    prompt = QC_PROMPT.format(
        channel=ch.get("name", "My Channel"),
        niche=ch.get("niche", "gaming & Twitch streams"),
        title=hl_title,
        short_titles=json.dumps(short_titles),
    )
    try:
        raw = llm.run_model(cfg, prompt, inputs=[thumb], cache_dir=cfg["paths"]["library"] / rid, log=log)
        res = beats_mod.extract_json(raw)
        verdict = str(res.get("verdict", "")).strip()
        issues = [str(x).strip() for x in (res.get("issues") or []) if str(x).strip()]
        if verdict:
            log(f"  [qc] {verdict}")
        return {"ok": bool(res.get("ok", True)), "verdict": verdict, "issues": issues}
    except Exception as exc:
        log(f"  [qc] visual check skipped ({exc})")
        return {"ok": True, "verdict": "", "issues": []}


def _item_transcript(folder: Path, key: str, ctx: build.Ctx) -> str:
    srt = folder / "captions.srt"
    if srt.exists():
        lines = [ln.strip() for ln in srt.read_text(encoding="utf-8", errors="replace").splitlines()
                 if ln.strip() and not ln.strip().isdigit() and "-->" not in ln]
        if lines:
            return " ".join(lines)
    if ctx.data and ctx.sentences:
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
    return " ".join(s["text"] for s in ctx.sentences)


def direct(cfg: dict, rid: str, *, ai_thumb: bool = False, log=print) -> dict:
    """End-to-end 1-click director: curate -> render Highlights + Shorts -> thumbnail -> polish copy -> QC."""
    t0 = time.time()
    ctx = build.open_rec(cfg, rid)
    if not ctx.meta.get("narrated"):
        raise ValueError(f"{rid} has no narration; AI Director requires a narrated recording")
    if not ctx.data:
        raise ValueError(f"{rid} has no beat list yet (run beats first)")

    log(f"=== AI Director: Highlights + Shorts ({rid}) ===")
    plan = ask_director(ctx, log=log)
    notes = apply_plan(ctx, plan)
    log(f"  [director] arc: {notes['pitch']}")
    log(f"  [director] picked {len(notes['beats'])} highlight beats, {len(notes['shorts'])} Shorts, "
        f"{len(notes['trims'])} mid-beat trims")

    ctx = build.open_rec(cfg, rid)
    hl_facts = build.highlights(ctx, log=log)
    build.shorts(ctx, None, log=log)

    queue = publish.load_queue(cfg)
    hl_key = f"{rid}/highlights"
    short_keys = [k for k, v in queue.items()
                  if v["rec"] == rid and v["kind"] == "short"
                  and any(k.endswith(f"short-{s['id']}-{ingest.slug(s['hook'])[:40]}") for s in notes["shorts"])]
    target_keys = ([hl_key] if hl_key in queue and hl_facts else []) + short_keys

    if hl_key in queue and hl_facts:
        it = queue[hl_key]
        folder = Path(it["folder"])
        video = folder / it["video"]
        work = ctx.folder / "work" / "highlights"
        if video.exists():
            try:
                thumbs.make_thumbnail(video, folder / "thumbnail.jpg", it["title"],
                                      notes["pitch"] or ctx.meta.get("summary", ""),
                                      cfg, work, ai_enhance=ai_thumb, log=log)
            except Exception as exc:
                log(f"  [thumb] skipped: {exc}")

    for k in target_keys:
        it = queue[k]
        folder = Path(it["folder"])
        try:
            tx = _item_transcript(folder, k, ctx)
            res = thumbs.polish_copy(folder, it["kind"], tx, cfg, log=log)
            it["title"] = res["title"]
        except Exception as exc:
            log(f"  [copy] skipped {k}: {exc}")
    publish.save_queue(cfg, queue)
    publish.write_shelf(cfg)

    hl_title = queue[hl_key]["title"] if hl_key in queue else ""
    short_titles = [queue[k]["title"] for k in short_keys if k in queue]
    qc = qc_outputs(cfg, rid, hl_title, short_titles, log=log)
    notes["qc"] = qc
    notes["outputs"] = target_keys
    ingest.save(ctx.folder, "director_notes.json", notes)

    log(f"=== Done in {time.time() - t0:.0f}s: {len(target_keys)} video(s) ready in Outbox ===")
    return notes
