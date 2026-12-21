"""Staging on YouTube, against the stand-in server in fake_youtube.py."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cuttingroom import config, publish, youtube   # noqa: E402
from fake_youtube import FakeYouTube               # noqa: E402

POST = """# Insane Final Boss Clutch | My Stream

- Kind: topic

The title and description are machine drafts.

## Title

Insane Final Boss Clutch | My Stream

## Description

That last-second parry saved the entire ranked run.

Chapters:
0:00 Intro
0:20 Final phase

## Captions

Upload captions.srt under Subtitles.
"""


class Staging(unittest.TestCase):
    def setUp(self) -> None:
        youtube.RETRY_PAUSE = 0
        youtube.LOGIN.update(status="idle", error="", url="")
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.fake = FakeYouTube()
        self.cfg = {k: dict(v) for k, v in config.DEFAULTS.items()}
        self.cfg["paths"] = {"sources": [], "library": root / "library", "outbox": root / "outbox"}
        self.cfg["youtube"].update(api=self.fake.base, client_secret=str(root / "secrets" / "client.json"),
                                   token=str(root / "secrets" / "token.json"), playlists={"topic": "PL-devlogs"})
        youtube.save_client(self.cfg, json.dumps(self.fake.client_file()).encode())
        self.folder = root / "outbox" / "rec1" / "topic-B21"
        self.folder.mkdir(parents=True)
        self.video = self.folder / "video.mp4"
        self.video.write_bytes(os.urandom(700_000))      # three pieces at 256 KB each
        (self.folder / "post.md").write_text(POST, encoding="utf-8")
        (self.folder / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        self.key = "rec1/topic-B21"
        publish.register(self.cfg, self.key, kind="topic", rec="rec1", title="Insane Final Boss Clutch | My Stream",
                         folder=self.folder, video=self.video, seconds=103.2)

    def tearDown(self) -> None:
        self.fake.close()
        self.tmp.cleanup()

    def sign_in(self) -> None:
        url = youtube.begin_login(self.cfg)
        page = urllib.request.urlopen(url, timeout=10).read().decode()   # the fake consent page redirects back
        self.assertIn("Connected to YouTube", page)
        for _ in range(100):
            if youtube.LOGIN["status"] != "waiting":
                break
            time.sleep(0.05)

    def stage(self, **kw) -> dict:
        return youtube.stage(self.cfg, self.key, log=lambda m: None, chunk=youtube.STEP, **kw)

    def test_sign_in_saves_a_token_and_the_channel(self) -> None:
        self.assertFalse(youtube.status(self.cfg)["connected"])
        self.sign_in()
        st = youtube.status(self.cfg)
        self.assertTrue(st["connected"])
        self.assertEqual(st["channel"], "Test Channel")
        self.assertEqual(st["login"]["status"], "done")

    def test_sign_in_rejects_a_reply_with_the_wrong_state(self) -> None:
        url = youtube.begin_login(self.cfg)
        back = url.split("redirect_uri=")[1].split("&")[0]
        back = urllib.request.unquote(back)
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(back + "?code=code-1&state=forged", timeout=10)
        self.assertFalse(youtube.status(self.cfg)["connected"])

    def test_a_web_client_file_is_refused(self) -> None:
        with self.assertRaises(youtube.YouTubeError):
            youtube.save_client(self.cfg, b'{"web": {"client_id": "x"}}')

    def test_staging_uploads_the_whole_file_as_private_with_its_details(self) -> None:
        self.sign_in()
        rec = self.stage()
        v = self.fake.videos[rec["id"]]
        self.assertEqual(v["bytes"], self.video.read_bytes())
        self.assertEqual(v["body"]["status"]["privacyStatus"], "private")
        self.assertFalse(v["body"]["status"]["selfDeclaredMadeForKids"])
        snip = v["body"]["snippet"]
        self.assertEqual(snip["title"], "Insane Final Boss Clutch | My Stream")
        self.assertIn("0:00 Intro", snip["description"])
        self.assertNotIn("Upload captions.srt", snip["description"])
        self.assertEqual(snip["categoryId"], "20")
        self.assertIn("gaming", snip["tags"])
        self.assertEqual(v["captions"]["text"], (self.folder / "captions.srt").read_bytes())
        self.assertEqual(v["playlists"], ["PL-devlogs"])
        self.assertEqual(rec["done"], ["captions", "playlist"])
        item = publish.load_queue(self.cfg)[self.key]
        self.assertEqual(item["status"], "staged")
        self.assertEqual(item["youtube"]["id"], rec["id"])

    def test_a_thumbnail_in_the_folder_is_sent(self) -> None:
        self.sign_in()
        (self.folder / "thumbnail.jpg").write_bytes(b"\xff\xd8jpeg")
        rec = self.stage()
        self.assertEqual(self.fake.videos[rec["id"]]["thumbnail"], b"\xff\xd8jpeg")
        self.assertIn("thumbnail", rec["done"])

    def test_dropped_pieces_are_resumed_and_the_file_arrives_intact(self) -> None:
        self.sign_in()
        self.fake.fail_puts = [2, 3]
        rec = self.stage()
        self.assertEqual(self.fake.videos[rec["id"]]["bytes"], self.video.read_bytes())
        self.assertEqual(len(self.fake.videos), 1)

    def test_an_upload_that_gives_up_continues_on_the_next_run(self) -> None:
        self.sign_in()
        self.fake.fail_puts = list(range(2, 2 + youtube.MAX_TRIES))
        with self.assertRaises(youtube.YouTubeError):
            self.stage()
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "ready")
        rec = self.stage()                         # same session, picks up after the first piece
        self.assertEqual(len(self.fake.sessions), 1)
        self.assertEqual(self.fake.videos[rec["id"]]["bytes"], self.video.read_bytes())

    def test_public_is_refused_before_anything_is_sent(self) -> None:
        self.sign_in()
        self.cfg["youtube"]["privacy"] = "public"
        with self.assertRaises(youtube.YouTubeError):
            self.stage()
        self.assertEqual(self.fake.sessions, {})

    def test_staging_twice_is_refused_unless_asked(self) -> None:
        self.sign_in()
        self.stage()
        with self.assertRaises(youtube.YouTubeError):
            self.stage()
        self.stage(again=True)
        self.assertEqual(len(self.fake.videos), 2)

    def test_an_expired_token_is_refreshed(self) -> None:
        self.sign_in()
        tok = youtube.load_token(self.cfg)
        tok["expires_at"] = time.time() - 10
        youtube.save_token(self.cfg, tok)
        self.stage()
        self.assertEqual(self.fake.refreshes, 1)

    def test_a_token_the_server_rejects_is_refreshed_once(self) -> None:
        self.sign_in()
        self.fake.valid_tokens.clear()
        self.stage()
        self.assertEqual(self.fake.refreshes, 1)

    def test_a_failed_extra_does_not_lose_the_upload(self) -> None:
        self.sign_in()
        self.cfg["youtube"]["playlists"] = {"topic": "PL-x"}
        real = youtube.add_to_playlist
        youtube.add_to_playlist = lambda *a: (_ for _ in ()).throw(youtube.YouTubeError("playlist: not found"))
        try:
            rec = self.stage()
        finally:
            youtube.add_to_playlist = real
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "staged")
        self.assertIn("playlist not added", rec["notes"][0])

    def test_sync_ticks_off_what_was_published_and_notices_what_was_deleted(self) -> None:
        self.sign_in()
        rec = self.stage()
        counts = youtube.sync(self.cfg, log=lambda m: None)
        self.assertEqual(counts, {"posted": 0, "waiting": 1, "gone": 0})
        self.fake.videos[rec["id"]]["status"]["privacyStatus"] = "public"
        youtube.sync(self.cfg, log=lambda m: None)
        item = publish.load_queue(self.cfg)[self.key]
        self.assertEqual(item["status"], "posted")
        self.assertTrue(item["posted"])
        publish.set_posted(item, False)
        self.assertEqual(item["status"], "staged")
        del self.fake.videos[rec["id"]]
        queue = publish.load_queue(self.cfg)
        queue[self.key]["status"] = "staged"
        publish.save_queue(self.cfg, queue)
        youtube.sync(self.cfg, log=lambda m: None)
        item = publish.load_queue(self.cfg)[self.key]
        self.assertEqual(item["status"], "ready")
        self.assertTrue(item["youtube"]["gone"])
        self.stage()                               # a deleted copy does not block staging again

    def test_a_rerender_keeps_the_record_and_shows_as_out_of_date(self) -> None:
        self.sign_in()
        rec = self.stage()
        self.video.write_bytes(os.urandom(300_000))
        publish.register(self.cfg, self.key, kind="topic", rec="rec1", title="t", folder=self.folder,
                         video=self.video, seconds=50)
        item = publish.load_queue(self.cfg)[self.key]
        self.assertEqual(item["youtube"]["id"], rec["id"])
        self.assertEqual(item["status"], "staged")
        self.assertNotEqual(youtube.stamp(self.video), item["youtube"]["stamp"])


    def test_a_set_aside_item_is_not_staged_and_comes_back_as_it_was(self) -> None:
        self.sign_in()
        publish.mark_skipped(self.cfg, "Boss Clutch")
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "skipped")
        with self.assertRaises(youtube.YouTubeError):
            self.stage()
        with self.assertRaises(youtube.YouTubeError):
            self.stage(again=True)
        self.assertEqual(self.fake.videos, {})
        publish.register(self.cfg, self.key, kind="topic", rec="rec1", title="Insane Final Boss Clutch | My Stream",
                         folder=self.folder, video=self.video, seconds=103.2)     # a re-render does not revive it
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "skipped")
        publish.mark_skipped(self.cfg, "Boss Clutch", False)
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "ready")
        self.stage()
        publish.mark_skipped(self.cfg, "Boss Clutch")                 # set aside with a draft already up
        counts = youtube.sync(self.cfg, log=lambda m: None)
        self.assertEqual(counts, {"posted": 0, "waiting": 0, "gone": 0})
        publish.mark_skipped(self.cfg, "Boss Clutch", False)
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "staged")

    def test_only_a_set_aside_item_can_have_its_files_deleted(self) -> None:
        with self.assertRaises(ValueError):
            publish.discard(self.cfg, self.key)                       # still ready: refused
        self.assertTrue(self.video.exists())
        publish.mark_skipped(self.cfg, "Boss Clutch")
        publish.discard(self.cfg, self.key)
        self.assertFalse(self.folder.exists())
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "skipped")   # remembered, so not remade
        queue = publish.load_queue(self.cfg)
        queue[self.key]["folder"] = str(Path(self.tmp.name))          # a queue entry pointing outside the outbox
        publish.save_queue(self.cfg, queue)
        with self.assertRaises(ValueError):
            publish.discard(self.cfg, self.key)
        self.assertTrue(Path(self.tmp.name).exists())

    def test_the_page_can_only_be_shown_places_that_belong_to_a_recording_or_item(self) -> None:
        from cuttingroom import ingest, ui
        lib = self.cfg["paths"]["library"] / "rec1"
        lib.mkdir(parents=True)
        ingest.save(lib, "meta.json", {"id": "rec1", "source": str(Path(self.tmp.name) / "inbox" / "a.mkv")})
        self.assertEqual(ui.where(self.cfg, {"key": self.key}), self.video)
        self.assertEqual(ui.where(self.cfg, {"rec": "rec1", "what": "source"}), Path(self.tmp.name) / "inbox" / "a.mkv")
        self.assertEqual(ui.where(self.cfg, {"rec": "rec1", "what": "outbox"}), self.cfg["paths"]["outbox"] / "rec1")
        self.assertEqual(ui.where(self.cfg, {"rec": "rec1", "what": "work"}), lib)
        self.video.unlink()
        self.assertEqual(ui.where(self.cfg, {"key": self.key}), self.folder)     # no video: the folder
        for bad in ({"rec": "..", "what": "work"}, {"rec": "rec1/..", "what": "work"}, {"rec": "nope", "what": "source"},
                    {"rec": "rec1", "what": "elsewhere"}, {"key": "nope"}, {"path": "C:/Windows"}):
            with self.assertRaises(ValueError):
                ui.where(self.cfg, bad)

    def test_a_posted_item_cannot_be_set_aside(self) -> None:
        publish.mark_posted(self.cfg, "Boss Clutch")
        with self.assertRaises(ValueError):
            publish.mark_skipped(self.cfg, "Boss Clutch")
        self.assertEqual(publish.load_queue(self.cfg)[self.key]["status"], "posted")


class Body(unittest.TestCase):
    def cfg(self) -> dict:
        return {"youtube": dict(config.DEFAULTS["youtube"])}

    def test_angle_brackets_and_the_placeholder_line_are_removed(self) -> None:
        body = youtube.video_body(self.cfg(), {"title": "A <b> title", "description": "(write one line on what this shows)\nx > y"})
        self.assertEqual(body["snippet"]["title"], "A b title")
        self.assertEqual(body["snippet"]["description"], "x  y")

    def test_a_long_or_empty_title_is_refused(self) -> None:
        for title in ("", "x" * 101):
            with self.assertRaises(youtube.YouTubeError):
                youtube.video_body(self.cfg(), {"title": title, "description": ""})

    def test_tags_from_post_md_replace_the_defaults_and_stay_under_the_limit(self) -> None:
        body = youtube.video_body(self.cfg(), {"title": "t", "description": "", "tags": ["one", "two words", "One"] + ["x" * 60] * 20})
        tags = body["snippet"]["tags"]
        self.assertEqual(tags[:2], ["one", "two words"])
        self.assertEqual(len(tags), 3)             # the duplicate is dropped; one long tag fits once
        self.assertLessEqual(sum(len(t) + 3 for t in tags), 500)

    def test_post_fields_reads_a_tags_section(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            Path(d, "post.md").write_text(POST + "\n## Tags\n\nspace game, ship builder\ndevlog\n", encoding="utf-8")
            self.assertEqual(publish.post_fields(Path(d))["tags"], ["space game", "ship builder", "devlog"])


if __name__ == "__main__":
    unittest.main()
