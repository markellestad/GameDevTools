"""Core logic tests: no ffmpeg, no GPU, no model. Run: python -m unittest discover -s tests"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cuttingroom import beats, edl, feedback, ingest, voice  # noqa: E402
from cuttingroom.config import DEFAULTS  # noqa: E402

TCFG = DEFAULTS["tighten"]
FPS = 60


def w(text, start, dur=0.3, conf=1.0):
    return {"word": text, "start": start, "end": start + dur, "conf": conf}


class Ids(unittest.TestCase):
    def test_obs_names(self):
        self.assertEqual(ingest.rec_id(Path("2026-11-11 14-45-55.mkv")), "2026-11-11_14-45-55")
        self.assertEqual(ingest.rec_id(Path("Replay 2026-08-10 14-47-23.mkv")), "2026-08-10_14-47-23_replay")
        self.assertEqual(ingest.rec_id(Path("ClutchClip.mp4")), "clutchclip")

    def test_two_cuts_of_one_recording_get_different_ids(self):
        a = ingest.rec_id(Path("2026-10-10 18-55-45.mkv"))
        b = ingest.rec_id(Path("2026-10-10 18-55-45-00.00.08.434-00.00.40.513.mkv"))
        self.assertNotEqual(a, b)


class Transcript(unittest.TestCase):
    def test_whisper_loop_is_removed_and_seam_closed(self):
        words = [w("it's", 0), w("one", 0.4), w("of", 0.8), w("the", 1.2), w("ones", 1.6)]
        words += [w(t, 2.0, 0.0) for t in ("where,", "um,", "it's", "one", "of", "the")]
        words += [w("ones", 2.0), w("where", 2.4), w("you", 2.8)]
        text = " ".join(x["word"] for x in ingest.clean_words(words))
        self.assertEqual(text, "it's one of the ones where you")

    def test_real_short_words_survive(self):
        words = [w("a", 0, 0.0), w("b", 0.1, 0.0), w("real", 0.2), w("word", 0.6)]
        self.assertEqual(len(ingest.clean_words(words)), 4)

    def test_sentences_split_on_punctuation_and_pause(self):
        words = [w("Hello", 0), w("there.", 0.4), w("Next", 0.8), w("bit", 1.2), w("later", 5.0)]
        s = ingest.split_sentences(words)
        self.assertEqual([x["text"] for x in s], ["Hello there.", "Next bit", "later"])
        self.assertEqual([x["id"] for x in s], ["S001", "S002", "S003"])

    def test_speech_spans_ignore_silence_and_bridge_short_pauses(self):
        rate = 16000
        x = np.zeros(rate * 10, dtype=np.float32)
        x[rate * 1:rate * 2] = 0.1
        x[int(rate * 2.2):rate * 3] = 0.1
        x[rate * 6:rate * 7] = 0.1
        spans = ingest.speech_spans(x, rate, -45.0, 0.5, 0.2)
        self.assertEqual(len(spans), 2)
        self.assertAlmostEqual(spans[0][0], 0.8, places=1)
        self.assertAlmostEqual(spans[0][1], 3.2, places=1)

    def test_span_without_words_is_noise(self):
        spans = [[0.0, 2.0], [10.0, 11.0]]
        self.assertEqual(ingest.keep_spans_with_words(spans, [w("hi", 0.5)]), [[0.0, 2.0]])


class Tighten(unittest.TestCase):
    def test_short_pause_kept_medium_cut_long_fast_forwarded(self):
        spans = [[0, 2], [2.5, 4], [6, 8], [20, 22]]
        segs = edl.tighten(spans, 0, 30, TCFG, FPS)
        self.assertEqual([(s.src_in, s.src_out, s.voice) for s in segs],
                         [(0, 4, True), (6, 8, True), (8, 20, False), (20, 22, True)])
        self.assertAlmostEqual(segs[2].speed, 12 / TCFG["speedup_target"], places=3)

    def test_very_long_silence_is_cut_in_the_middle(self):
        segs = edl.tighten([[0, 2], [302, 304]], 0, 400, TCFG, FPS)
        fast = [s for s in segs if not s.voice]
        self.assertEqual(len(fast), 2)
        self.assertLessEqual(sum(s.out_dur(FPS) for s in fast), TCFG["speedup_max_out"] + 0.1)

    def test_shorts_never_fast_forward(self):
        segs = edl.tighten([[0, 2], [20, 22]], 0, 30, TCFG, FPS, speedup=False)
        self.assertTrue(all(s.voice and s.speed == 1.0 for s in segs))

    def test_every_segment_is_a_whole_number_of_frames(self):
        segs = edl.tighten([[0.013, 2.337], [9.901, 14.449]], 0, 30, TCFG, FPS)
        for s in segs:
            self.assertAlmostEqual(s.out_dur(FPS) * FPS, round(s.out_dur(FPS) * FPS), places=6)

    def test_map_time(self):
        segs = [edl.Seg(10, 12), edl.Seg(20, 28, 4.0, False), edl.Seg(28, 30)]
        self.assertAlmostEqual(edl.map_time(segs, FPS, 11), 1.0)
        self.assertAlmostEqual(edl.map_time(segs, FPS, 15), 2.0)
        self.assertAlmostEqual(edl.map_time(segs, FPS, 24), 3.0)
        self.assertAlmostEqual(edl.map_time(segs, FPS, 29), 5.0)
        self.assertAlmostEqual(edl.total(segs, FPS), 6.0)


class GameBed(unittest.TestCase):
    def test_a_fast_forward_is_bridged_at_normal_speed_and_a_cut_is_crossfaded(self):
        segs = [edl.Seg(10, 20), edl.Seg(20, 40, 8.0, False), edl.Seg(40, 50), edl.Seg(52, 60)]
        runs = edl.bed_runs(segs, FPS, 0.5, 1000.0)
        self.assertEqual(len(runs), 3)
        a, b, c = runs
        self.assertEqual((a["out"], a["src"], a["fade_in"]), (0.0, 10.0, 0.0))
        self.assertAlmostEqual(a["len"], 10 + 1.25 + 0.25)
        self.assertAlmostEqual(b["src"] + 0.25, 40 - 1.25)
        self.assertAlmostEqual(b["out"] + 0.25, 10 + 1.25)
        self.assertAlmostEqual(c["out"] + c["len"], edl.total(segs, FPS))

    def test_unbroken_picture_has_no_seam(self):
        self.assertEqual(len(edl.bed_runs([edl.Seg(0, 5), edl.Seg(5, 9)], FPS, 0.5, 100.0)), 1)


class ChaptersAndCaptions(unittest.TestCase):
    def test_youtube_chapter_rules(self):
        ch = edl.chapters([(3.0, "A"), (8.0, "B"), (40.0, "C"), (60.0, "X"), (95.0, "D"), (99.0, "E")], 100.0)
        self.assertEqual([t for t, _ in ch], [0.0, 40.0, 60.0])
        self.assertEqual(edl.chapters([(0.0, "A"), (50.0, "B")], 100.0), [])

    def test_words_follow_the_cut_and_snap_onto_speech(self):
        spans = [[2.0, 5.0], [10.0, 14.0]]
        words = [w("So", 9.3, 0.5), w("the", 10.1), w("way", 10.5), w("stray", 7.0)]
        snapped = edl.snap_words(words, spans)
        self.assertEqual(snapped[0]["start"], 10.0)
        cues = edl.caption_cues(snapped, [edl.Seg(10, 12), edl.Seg(12, 14)], FPS)
        self.assertEqual(" ".join(c[2] for c in cues), "So the way")


SENT = [{"id": f"S{i:03d}", "i0": i, "i1": i, "start": i * 10.0, "end": i * 10.0 + 8, "text": f"line {i}"}
        for i in range(1, 9)]


class Beats(unittest.TestCase):
    def good(self):
        return {"session_summary": "A stream.", "beats": [
            {"first": "S001", "last": "S003", "start_at": "S002", "title": "One", "summary": "s", "standalone": 5},
            {"first": "S005", "last": "S008", "title": "Two", "summary": "s", "standalone": 9}],
            "shorts": [{"first": "S005", "last": "S006", "hook": "hook"}, {"first": "S999", "last": "S001"}]}

    def test_valid_reply_and_round_trip(self):
        d = beats.validate(self.good(), SENT, 45)
        self.assertEqual([b["id"] for b in d["beats"]], ["B01", "B02"])
        self.assertEqual(d["beats"][1]["standalone"], 5)
        self.assertEqual(len(d["shorts"]), 1)
        cfg = {k: dict(v) for k, v in DEFAULTS.items()}
        spans = [[s["start"], s["end"]] for s in SENT]
        meta = {"id": "rec", "duration": 90.0, "talk_ratio": 0.7}
        text = beats.review_text(meta, d, SENT, spans, cfg)
        d2 = beats.apply_review(d, text)
        self.assertEqual(d2["order"], ["B01", "B02"])

    def test_window_clamps_tightly_against_adjacent_sentence(self):
        tight = [
            {"id": "S001", "start": 10.0, "end": 12.0, "text": "Prev."},
            {"id": "S002", "start": 12.06, "end": 14.0, "text": "Target."},
            {"id": "S003", "start": 14.08, "end": 16.0, "text": "Next."},
        ]
        a, b = beats.window(tight, "S002", "S002")
        self.assertGreater(a, 12.0)
        self.assertLess(b, 14.08)

    def test_json_extracted_from_fence(self):
        self.assertEqual(beats.extract_json('Sure!\n```json\n{"a": 1}\n```'), {"a": 1})


class FeedbackAndVoice(unittest.TestCase):
    def test_filler_counts_and_measured_fallback(self):
        self.assertEqual(feedback.fillers("Um, I mean, kind of. Kind of!"), {"um": 1, "i mean": 1, "kind of": 2})

    def test_voice_alignment(self):
        orig = [{"id": "S001", "i0": 0, "i1": 0, "start": 0.0, "end": 3.0, "text": "Watch this boss parry timing right here."},
                {"id": "S002", "i0": 0, "i1": 0, "start": 4.0, "end": 7.0, "text": "If you dodge late you lose the entire run."}]
        new = [{"id": "T1", "i0": 0, "i1": 0, "start": 0.0, "end": 2.5, "text": "If you dodge too late you lose the whole run."}]
        m = voice.align(orig, new)
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0][:2], (1, 1))


if __name__ == "__main__":
    unittest.main()
