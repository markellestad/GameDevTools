"""Phase 1 audio tests: mixed-track spans, track-bleed correlation, tail trimming, voice dynamics."""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cuttingroom import edl, ingest, render  # noqa: E402
from cuttingroom.config import DEFAULTS  # noqa: E402


def w(text, start, dur=0.3, conf=0.95):
    return {"word": text, "start": start, "end": start + dur, "conf": conf}


class TrackBleed(unittest.TestCase):
    def test_independent_tracks_score_low_correlation(self):
        rng = np.random.default_rng(42)
        a = rng.normal(0, 0.1, 4000 * 10).astype(np.float32)
        b = rng.normal(0, 0.1, 4000 * 10).astype(np.float32)
        self.assertLess(ingest.track_correlation(a, b, rate=4000), 0.15)

    def test_correlated_bleed_tracks_score_high(self):
        rng = np.random.default_rng(7)
        shared = rng.normal(0, 0.1, 4000 * 10).astype(np.float32)
        extra = rng.normal(0, 0.03, 4000 * 10).astype(np.float32)
        corr = ingest.track_correlation(shared, shared + extra, rate=4000)
        self.assertGreater(corr, 0.85)

    def test_silent_tracks_return_zero_not_nan(self):
        z = np.zeros(4000 * 5, dtype=np.float32)
        self.assertEqual(ingest.track_correlation(z, z, rate=4000), 0.0)


class WordSpansAndTails(unittest.TestCase):
    def test_spans_from_words_splits_pauses_and_drops_silent_menu_intro(self):
        # 60s of music-only menu, then two spoken phrases separated by 5s, then 10s of coughing (no words).
        words = [w("Welcome", 60.0), w("back.", 60.4), w("Now", 66.0), w("fight.", 66.4)]
        spans = ingest.spans_from_words(words, duration=80.0, min_silence=0.5, pad=0.2)
        self.assertEqual(len(spans), 2)
        self.assertAlmostEqual(spans[0][0], 59.8, places=2)
        self.assertAlmostEqual(spans[0][1], 60.9, places=2)
        self.assertAlmostEqual(spans[1][0], 65.8, places=2)
        self.assertAlmostEqual(spans[1][1], 66.9, places=2)

    def test_spans_from_words_drops_low_conf_tiny_blip(self):
        words = [w("uh", 1.0, dur=0.1, conf=0.15), w("Real", 10.0), w("speech.", 10.4)]
        spans = ingest.spans_from_words(words, duration=20.0)
        self.assertEqual(len(spans), 1)
        self.assertGreater(spans[0][0], 9.0)

    def test_trim_span_tails_clips_trailing_cough_bridged_onto_speech(self):
        # Energy span ran from 10s to 18s because of coughing after the last word at 12.3s.
        spans = [[10.0, 18.0]]
        words = [w("Hello", 10.2), w("world.", 12.0, dur=0.3)]
        trimmed = ingest.trim_span_tails(spans, words, pad=0.2, max_tail=0.6)
        self.assertEqual(len(trimmed), 1)
        self.assertAlmostEqual(trimmed[0][0], 10.0, places=2)
        self.assertAlmostEqual(trimmed[0][1], 13.1, places=2)  # 12.3 + 0.8 max


class VoiceDynamicsAndBleedRender(unittest.TestCase):
    def _cfg(self, mode="broadcast"):
        cfg = {k: dict(v) for k, v in DEFAULTS.items()}
        cfg["render"]["voice_dynamics"] = mode
        return cfg

    def test_smooth_game_disabled_on_bleed_and_mixed(self):
        cfg = self._cfg()
        self.assertTrue(render.smooth_game({"n_audio": 2, "audio_mode": "separate"}, cfg))
        self.assertFalse(render.smooth_game({"n_audio": 2, "audio_mode": "bleed"}, cfg))
        self.assertFalse(render.smooth_game({"n_audio": 1, "audio_mode": "mixed"}, cfg))

    def test_seg_command_uses_broadcast_compressor_on_voice_and_gentle_on_mixed(self):
        cfg = self._cfg("broadcast")
        lv = {"mic_gain": 2.0, "game_gain": -4.0}
        seg = edl.Seg(0.0, 5.0, 1.0, True)
        sep_meta = {"source": "a.mkv", "name": "a.mkv", "width": 1920, "height": 1080,
                    "n_audio": 2, "mic_stream": 1, "audio_mode": "separate"}
        cmd_sep = " ".join(str(c) for c in render.seg_command(sep_meta, seg, lv, cfg, Path("o.mov")))
        self.assertIn("acompressor=threshold=-24dB:ratio=3.5", cmd_sep)

        bleed_meta = {**sep_meta, "audio_mode": "bleed"}
        cmd_bleed = " ".join(str(c) for c in render.seg_command(bleed_meta, seg, lv, cfg, Path("o.mov")))
        self.assertIn("[0:a:1]", cmd_bleed)
        self.assertNotIn("amix", cmd_bleed)
        self.assertIn("acompressor=threshold=-22dB:ratio=2.2", cmd_bleed)

        cfg_off = self._cfg("off")
        cmd_off = " ".join(str(c) for c in render.seg_command(sep_meta, seg, lv, cfg_off, Path("o.mov")))
        self.assertNotIn("acompressor", cmd_off)

    def test_atempo_chain_stays_within_safe_bounds(self):
        self.assertEqual(render.atempo_chain(1.0), "")
        self.assertEqual(render.atempo_chain(5.176), "atempo=2.0,atempo=2.0,atempo=1.294000,")
        self.assertEqual(render.atempo_chain(8.0), "atempo=2.0,atempo=2.0,atempo=2.000000,")
        self.assertEqual(render.atempo_chain(0.25), "atempo=0.5,atempo=0.500000,")
        cfg = self._cfg("broadcast")
        lv = {"mic_gain": 2.0, "game_gain": 15.0}
        seg = edl.Seg(1150.9333, 1163.8833, 5.176, False)
        mixed_meta = {"source": "a.mp4", "name": "a.mp4", "width": 1920, "height": 1080,
                      "n_audio": 1, "mic_stream": 0, "audio_mode": "mixed"}
        cmd = " ".join(str(c) for c in render.seg_command(mixed_meta, seg, lv, cfg, Path("o.mov")))
        self.assertIn("atempo=2.0,atempo=2.0,atempo=1.294000,", cmd)
        self.assertNotIn("atempo=5.176", cmd)


if __name__ == "__main__":
    unittest.main()
