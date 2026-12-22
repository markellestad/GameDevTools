"""Streamer Edition tests: Twitch Clips, split_cam facecam layout, settings wizard, API key, & zero-leak check."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cuttingroom import build, cardart, config, director, ingest, llm, publish, thumbs, ui  # noqa: E402


class StreamerFacecamSplit(unittest.TestCase):
    def _cfg(self, corner="bottom_left", fw=0.24, fh=0.30, split=0.34):
        cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in config.DEFAULTS.items()}
        cfg["shorts"].update(framing="split_cam", facecam_corner=corner, facecam_w=fw, facecam_h=fh, facecam_split=split)
        return cfg

    def test_split_cam_all_four_corners(self):
        for corner, expect_x, expect_y in [
            ("bottom_left", ":0:ih-ih*", "ih-ih*0.300"),
            ("bottom_right", "iw-iw*0.240:ih-ih*0.300", "ih-ih*0.300"),
            ("top_left", ":0:0", ":0:0"),
            ("top_right", "iw-iw*0.240:0", ":0"),
        ]:
            vf = thumbs.short_vfilter("split_cam", 0.5, "captions.ass", cfg=self._cfg(corner))
            self.assertIn("vstack=inputs=2", vf)
            self.assertIn("ass=captions.ass", vf)
            self.assertIn("split=2[csrc][gsrc]", vf)
            self.assertIn(expect_y, vf)
            if corner == "bottom_right":
                self.assertIn(expect_x, vf)

    def test_split_cam_margin_v_sits_below_facecam_seam(self):
        cfg = self._cfg(split=0.34)
        mv = build._caption_margin_v("split_cam", cfg)
        self.assertGreater(mv, int(1920 * 0.34))
        self.assertLess(mv, int(1920 * 0.45))
        self.assertEqual(build._caption_margin_v("zoom", cfg), 1320)

    def test_choose_short_framing_respects_no_facecam(self):
        cfg = self._cfg(corner="none")
        mode, fx = thumbs.choose_short_framing(Path("missing.mp4"), 0.0, 10.0, cfg, Path("."))
        self.assertEqual(mode, "zoom")
        self.assertEqual(fx, 0.5)

    def test_karaoke_ass_uses_custom_margin_v(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cap.ass"
            publish.captions_ass_karaoke([[(0.0, 0.4, "INSANE"), (0.4, 0.9, "CLUTCH")]], p, margin_v=680)
            txt = p.read_text(encoding="utf-8")
            self.assertIn(",680,1", txt)
            self.assertIn("INSANE", txt)


class SettingsAndApiKey(unittest.TestCase):
    def test_save_and_load_user_settings_and_api_key(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in config.DEFAULTS.items()}
            cfg["llm"]["api_key_file"] = str(root / "secrets" / "gemini_key.txt")

            # API key save / mask / clear
            st0 = llm.key_status(cfg)
            self.assertFalse(st0["configured"])
            st1 = llm.save_api_key(cfg, "AIzaSyExampleKeyForUnitTest1234")
            self.assertTrue(st1["configured"])
            self.assertEqual(st1["masked"], "AIza...1234")
            self.assertEqual(llm.get_api_key(cfg), "AIzaSyExampleKeyForUnitTest1234")
            st2 = llm.save_api_key(cfg, "")
            self.assertFalse(st2["configured"])

            # Browser settings patch persistence
            ui.apply_settings({
                "sources": "C:\\Videos\\OBS\nC:\\Downloads\\TwitchClips",
                "channel": {"name": "AceStream", "niche": "FPS", "tone": "energetic",
                            "links": "Twitch: https://twitch.tv/acestream\nDiscord: https://discord.gg/abc"},
                "shorts": {"framing": "split_cam", "facecam_corner": "bottom_right",
                           "facecam_w": 0.25, "facecam_h": 0.28, "facecam_split": 0.36, "max_seconds": 40, "prefill": 6},
                "thumbnails": {"auto": True, "ai_enhance": True, "style": "neon"},
                "auto": {"polish_copy": True},
            }, root=root)
            saved = json.loads((root / "user_settings.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["paths"]["sources"], ["C:\\Videos\\OBS", "C:\\Downloads\\TwitchClips"])
            self.assertEqual(saved["channel"]["name"], "AceStream")
            self.assertEqual(saved["shorts"]["facecam_corner"], "bottom_right")
            self.assertEqual(saved["thumbnails"]["style"], "neon")


class GenericPackagingAndPrivacy(unittest.TestCase):
    def test_post_md_uses_generic_channel_links(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in config.DEFAULTS.items()}
            cfg["channel"]["links"] = ["Twitch: https://twitch.tv/demo", "Discord: https://discord.gg/demo"]
            publish.write_post(folder, cfg, kind="highlights", title="Stream Highlights", summary="Best plays.",
                               video=folder / "v.mp4", facts={"seconds": 120, "size": "1920x1080", "fps": 60, "lufs": -14.0},
                               chapters=[], source="vod.mp4", notes=[])
            txt = (folder / "post.md").read_text(encoding="utf-8")
            self.assertIn("https://twitch.tv/demo", txt)
            self.assertIn("https://discord.gg/demo", txt)

    def test_bold_font_discovery_returns_path_or_empty(self):
        p = cardart.find_bold_font("")
        self.assertIsInstance(p, str)
        if p:
            self.assertTrue(Path(p).is_file())

    def test_talk_label_flags_twitch_clips(self):
        self.assertEqual(publish.talk_label({"is_clip": True, "narrated": True, "talk_ratio": 0.5, "n_words": 20}), "clip")

    def test_archive_hides_and_restores_recording(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in config.DEFAULTS.items()}
            cfg["paths"] = {"sources": [], "library": root / "library", "outbox": root / "outbox", "coach": root / "coach"}
            rec = root / "library" / "clip1"
            rec.mkdir(parents=True)
            ingest.save(rec, "meta.json", {"id": "clip1", "source": str(root / "c.mp4"), "name": "c.mp4",
                                           "start": "2026-12-21T10:00:00", "duration": 25.0, "narrated": False,
                                           "is_clip": True, "n_audio": 1, "talk_ratio": 0.0, "n_words": 0})
            self.assertFalse(ui.shelf(cfg)["recs"][0]["archived"])
            self.assertEqual(ui.set_archived(cfg, ["clip1"], True), 1)
            self.assertTrue(ui.shelf(cfg)["recs"][0]["archived"])
            self.assertEqual(ui.set_archived(cfg, ["clip1"], False), 1)
            self.assertFalse(ui.shelf(cfg)["recs"][0]["archived"])

    def test_director_plan_allows_split_cam_and_syncs_beats_txt(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in config.DEFAULTS.items()}
            cfg["paths"] = {"sources": [], "library": root / "library", "outbox": root / "outbox", "coach": root / "coach"}
            rec = root / "library" / "vod1"
            rec.mkdir(parents=True)
            ingest.save(rec, "meta.json", {"id": "vod1", "source": str(root / "v.mp4"), "name": "v.mp4",
                                           "start": "2026-12-21T10:00:00", "duration": 60.0, "narrated": True,
                                           "n_audio": 1, "talk_ratio": 0.6, "n_words": 10})
            sents = [{"id": "S001", "i0": 0, "i1": 2, "start": 1.0, "end": 5.0, "text": "Intro line."},
                     {"id": "S002", "i0": 3, "i1": 5, "start": 6.0, "end": 12.0, "text": "Big clutch play!"},
                     {"id": "S003", "i0": 6, "i1": 8, "start": 13.0, "end": 19.0, "text": "Insane reaction!"}]
            ingest.save(rec, "sentences.json", sents)
            ingest.save(rec, "spans.json", [[1.0, 19.0]])
            ingest.save(rec, "beats.json", {
                "summary": "VOD", "source": "llm",
                "beats": [{"id": "B01", "first": "S001", "last": "S003", "start_at": "S001",
                           "title": "Raw", "summary": "s", "standalone": 5, "marks": ""}],
                "shorts": [],
            })
            ctx = build.open_rec(cfg, "vod1")
            plan = director.validate_plan({
                "devlog_pitch": "Highlight arc.",
                "devlog_beats": [{"id": "B01", "title": "Final Clutch", "start_at": "S002", "last": "S003", "trim": []}],
                "shorts": [{"beat": "B01", "first": "S002", "last": "S003", "hook": "Insane clutch",
                            "framing": "split_cam", "focus_x": 0.5}],
                "dropped": [],
            }, ctx.data, ctx.sentences, 45.0, allow_split_cam=True)
            director.apply_plan(ctx, plan)
            reopened = build.open_rec(cfg, "vod1")
            self.assertEqual(reopened.data["beats"][0]["title"], "Final Clutch")
            self.assertEqual(reopened.data["shorts"][0]["framing"], "split_cam")
            self.assertIsNotNone(ui.recording(cfg, "vod1")["director"])

    def test_no_personal_or_private_strings_in_distribution(self):
        root = Path(__file__).resolve().parent.parent
        forbidden = ["Users\\marke", "Users/marke", "markellestad", "Infinite Empire",
                     "Ethnocentric", "4513600", "U5jBsq39xe", "C:\\Python313", "caplog"]
        scanned = 0
        for p in root.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in (".py", ".html", ".toml", ".cmd", ".md"):
                continue
            if p.name == "test_streamer.py":
                continue
            txt = p.read_text(encoding="utf-8", errors="replace")
            scanned += 1
            for needle in forbidden:
                self.assertNotIn(needle.lower(), txt.lower(), f"Found forbidden string {needle!r} in {p}")
        self.assertGreater(scanned, 15)


if __name__ == "__main__":
    unittest.main()
