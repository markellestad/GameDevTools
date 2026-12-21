"""Staging on YouTube: upload a finished video as a private draft and fill in its details.

The owner publishes by hand in YouTube Studio. Nothing in this file can make a video public,
change a video that is already up, or delete one: it uploads, then adds a thumbnail, captions
and a playlist entry to the video it just uploaded, and reads visibility back.

Standard library only. Sign-in is Google's installed-app flow (browser consent, loopback
redirect, PKCE); the client file and the token live in `secrets/`, which git ignores.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import secrets
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import publish
from .config import ROOT

SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
STEP = 256 * 1024                       # resumable chunks must be a multiple of this
ALLOWED_PRIVACY = ("private", "unlisted")
RETRY_PAUSE = 2.0                       # seconds, doubled per failed try (tests set it to 0)
MAX_TRIES = 6
LOGIN_MINUTES = 10

HINTS = {
    "quotaExceeded": "today's YouTube API allowance is used up; it resets at midnight Pacific time",
    "uploadLimitExceeded": "YouTube says this channel has reached its upload limit for now",
    "youtubeSignupRequired": "that Google account has no YouTube channel",
    "accessNotConfigured": "the YouTube Data API v3 is not switched on for the Google Cloud project",
    "invalidTitle": "YouTube rejected the title (empty, over 100 characters, or it has < or >)",
    "invalidDescription": "YouTube rejected the description (over 5,000 characters, or it has < or >)",
    "invalidTags": "YouTube rejected the tags (over 500 characters in total)",
}


class YouTubeError(RuntimeError):
    def __init__(self, message: str, status: int = 0, reason: str = "") -> None:
        super().__init__(message)
        self.status, self.reason = status, reason


# ------------------------------------------------------------------ plumbing

def _path(cfg: dict, key: str) -> Path:
    p = Path(cfg["youtube"][key])
    return p if p.is_absolute() else ROOT / p


def _http(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
          timeout: float = 120) -> tuple[int, dict, bytes]:
    u = urllib.parse.urlsplit(url)
    conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(u.netloc, timeout=timeout)
    try:
        conn.request(method, (u.path or "/") + ("?" + u.query if u.query else ""), body=body, headers=headers or {})
        r = conn.getresponse()
        data = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data
    finally:
        conn.close()


def _fail(status: int, data: bytes, what: str) -> None:
    reason, msg = "", ""
    try:
        err = json.loads(data).get("error")
        if isinstance(err, dict):
            msg = err.get("message", "")
            reason = (err.get("errors") or [{}])[0].get("reason", "")
        elif err:
            reason, msg = str(err), json.loads(data).get("error_description", str(err))
    except (ValueError, AttributeError):
        msg = data[:300].decode("utf-8", "replace")
    raise YouTubeError(f"{what}: {HINTS.get(reason) or msg or f'HTTP {status}'}", status, reason)


# ------------------------------------------------------------------ client file and token

def client(cfg: dict) -> dict:
    p = _path(cfg, "client_secret")
    if not p.exists():
        raise YouTubeError("YouTube is not set up yet: open the app and press Connect YouTube, or see the README")
    return _check_client(json.loads(p.read_text(encoding="utf-8")))


def _check_client(data: dict) -> dict:
    c = data.get("installed") if isinstance(data, dict) else None
    if not c and isinstance(data, dict) and "web" in data:
        raise YouTubeError("that is a Web application client; create one of type Desktop app instead")
    if not c or not all(c.get(k) for k in ("client_id", "client_secret", "auth_uri", "token_uri")):
        raise YouTubeError("that is not a Google OAuth client file (expected the JSON downloaded for a Desktop app client)")
    return c


def save_client(cfg: dict, raw: bytes) -> None:
    try:
        data = json.loads(raw)
    except ValueError:
        raise YouTubeError("that file is not JSON") from None
    _check_client(data)
    p = _path(cfg, "client_secret")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1), encoding="utf-8")


def load_token(cfg: dict) -> dict:
    p = _path(cfg, "token")
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_token(cfg: dict, tok: dict) -> None:
    p = _path(cfg, "token")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(tok, indent=1), encoding="utf-8")


def logout(cfg: dict) -> None:
    """Forget the sign-in on this machine. (Access can also be removed at myaccount.google.com/permissions.)"""
    p = _path(cfg, "token")
    if p.exists():
        p.unlink()


def _token_request(c: dict, fields: dict) -> dict:
    status, _, data = _http("POST", c["token_uri"], {"Content-Type": "application/x-www-form-urlencoded"},
                            urllib.parse.urlencode(fields).encode())
    if status != 200:
        if b"invalid_grant" in data:
            raise YouTubeError("the YouTube sign-in has expired or was withdrawn: connect again", status, "invalid_grant")
        _fail(status, data, "sign-in")
    return json.loads(data)


_token_lock = threading.Lock()


def access_token(cfg: dict, force: bool = False) -> str:
    with _token_lock:
        tok = load_token(cfg)
        if not tok.get("refresh_token"):
            raise YouTubeError("not signed in to YouTube: press Connect YouTube in the app, or run `cr yt login`")
        if force or tok.get("expires_at", 0) - 90 < time.time():
            c = client(cfg)
            new = _token_request(c, {"client_id": c["client_id"], "client_secret": c["client_secret"],
                                     "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
            tok["access_token"] = new["access_token"]
            tok["expires_at"] = time.time() + float(new.get("expires_in", 3600))
            if new.get("refresh_token"):
                tok["refresh_token"] = new["refresh_token"]
            save_token(cfg, tok)
        return tok["access_token"]


def _authed(cfg: dict, method: str, url: str, headers: dict | None = None, body: bytes | None = None,
            timeout: float = 120) -> tuple[int, dict, bytes]:
    """One request with the bearer token; a 401 gets one retry with a fresh token."""
    for attempt in (0, 1):
        h = {"Authorization": "Bearer " + access_token(cfg, force=attempt == 1), **(headers or {})}
        status, hdrs, data = _http(method, url, h, body, timeout)
        if status != 401:
            break
    return status, hdrs, data


def call(cfg: dict, method: str, path: str, query: dict | None = None, body=None, headers: dict | None = None,
         upload: bool = False, what: str = "YouTube") -> dict:
    """A Data API call that must succeed. `body` is bytes, or a dict sent as JSON."""
    url = cfg["youtube"]["api"].rstrip("/") + ("/upload" if upload else "") + "/youtube/v3/" + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = dict(headers or {})
    if isinstance(body, dict):
        body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=UTF-8"
    status, _, data = _authed(cfg, method, url, headers, body)
    if not 200 <= status < 300:
        _fail(status, data, what)
    return json.loads(data) if data.strip() else {}


def status(cfg: dict) -> dict:
    tok = load_token(cfg)
    return {"configured": _path(cfg, "client_secret").exists(), "connected": bool(tok.get("refresh_token")),
            "channel": (tok.get("channel") or {}).get("title", ""), "privacy": cfg["youtube"]["privacy"],
            "login": {"status": LOGIN["status"], "error": LOGIN["error"],
                      "url": LOGIN["url"] if LOGIN["status"] == "waiting" else ""}}


# ------------------------------------------------------------------ sign-in

LOGIN = {"status": "idle", "error": "", "url": ""}
_login_lock = threading.Lock()

_DONE_PAGE = """<!doctype html><meta charset="utf-8"><title>Cutting Room</title>
<body style="font:16px/1.5 Segoe UI,sans-serif;background:#14161a;color:#d8dce3;display:grid;place-items:center;height:90vh">
<div style="max-width:520px;text-align:center"><h2>{head}</h2><p>{text}</p></div>"""


def begin_login(cfg: dict) -> str:
    """Start listening for Google's redirect on a free local port; returns the consent page address."""
    with _login_lock:
        if LOGIN["status"] == "waiting":
            return LOGIN["url"]
        c = client(cfg)
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        box: dict = {}

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                url = urllib.parse.urlsplit(self.path)
                q = urllib.parse.parse_qs(url.query)
                if url.path != "/" or not (q.get("code") or q.get("error")):
                    self.send_error(404)
                    return
                if q.get("state", [""])[0] != state:
                    self.send_error(400, "state does not match")
                    return
                try:
                    if q.get("error"):
                        raise YouTubeError("Google did not grant access (" + q["error"][0] + ")")
                    name = _finish_login(cfg, c, q["code"][0], verifier, box["redirect"])
                    box["ok"] = name
                    page = _DONE_PAGE.format(head="Connected to YouTube", text=f"Cutting Room can now stage videos on "
                                             f"<b>{name}</b> as private drafts. You can close this tab.")
                except Exception as exc:   # show it in the tab and in the app
                    box["error"] = str(exc)
                    page = _DONE_PAGE.format(head="That did not work", text=str(exc))
                body = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Redirect)
        server.timeout = 1
        box["redirect"] = f"http://127.0.0.1:{server.server_address[1]}/"
        url = c["auth_uri"] + "?" + urllib.parse.urlencode({
            "client_id": c["client_id"], "redirect_uri": box["redirect"], "response_type": "code", "scope": SCOPE,
            "access_type": "offline", "prompt": "consent", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        LOGIN.update(status="waiting", error="", url=url)

        def wait() -> None:
            deadline = time.time() + LOGIN_MINUTES * 60
            while not ("ok" in box or "error" in box) and time.time() < deadline:
                server.handle_request()
            server.server_close()
            if "ok" in box:
                LOGIN.update(status="done", error="")
            else:
                LOGIN.update(status="failed", error=box.get("error") or "nobody finished the sign-in in time")

        threading.Thread(target=wait, daemon=True).start()
        return url


def _finish_login(cfg: dict, c: dict, code: str, verifier: str, redirect: str) -> str:
    new = _token_request(c, {"code": code, "client_id": c["client_id"], "client_secret": c["client_secret"],
                             "redirect_uri": redirect, "grant_type": "authorization_code", "code_verifier": verifier})
    if not new.get("refresh_token"):
        raise YouTubeError("Google returned no long-lived token; remove Cutting Room at "
                           "myaccount.google.com/permissions and connect again")
    save_token(cfg, {"access_token": new["access_token"], "refresh_token": new["refresh_token"],
                     "expires_at": time.time() + float(new.get("expires_in", 3600))})
    try:
        items = call(cfg, "GET", "channels", {"part": "snippet", "mine": "true"}, what="reading the channel").get("items")
        if not items:
            raise YouTubeError(HINTS["youtubeSignupRequired"])
    except YouTubeError:
        logout(cfg)
        raise
    tok = load_token(cfg)
    tok["channel"] = {"id": items[0]["id"], "title": items[0]["snippet"]["title"]}
    save_token(cfg, tok)
    return tok["channel"]["title"]


def login(cfg: dict, log=print) -> str:
    """Sign in from the command line: opens the browser and waits."""
    url = begin_login(cfg)
    log("Opening Google's sign-in page. If no browser opens, paste this address into one on this PC:\n" + url)
    webbrowser.open(url)
    while LOGIN["status"] == "waiting":
        time.sleep(0.5)
    if LOGIN["status"] != "done":
        raise YouTubeError(LOGIN["error"])
    return status(cfg)["channel"]


# ------------------------------------------------------------------ what gets sent

def _clean(text: str) -> str:
    return text.replace("<", "").replace(">", "").strip()


def video_body(cfg: dict, fields: dict) -> dict:
    """The video resource for an upload. Refuses any visibility other than private or unlisted."""
    y = cfg["youtube"]
    if y["privacy"] not in ALLOWED_PRIVACY:
        raise YouTubeError("[youtube] privacy must be private or unlisted: publishing is done by hand in YouTube Studio")
    title = _clean(fields.get("title", ""))
    if not title or len(title) > 100:
        raise YouTubeError(f"the title in post.md must be 1 to 100 characters (it is {len(title)})")
    lines = [ln for ln in fields.get("description", "").splitlines() if not ln.startswith("(write one line")]
    description = _clean("\n".join(lines))
    if len(description.encode("utf-8")) > 5000:
        raise YouTubeError("the description in post.md is over YouTube's 5,000 character limit")
    tags, used = [], 0
    for tag in fields.get("tags") or y["tags"]:
        tag = _clean(str(tag)).replace(",", " ")
        cost = len(tag) + (2 if " " in tag else 0) + 1     # YouTube counts quotes and separators
        if tag and tag.lower() not in [t.lower() for t in tags] and used + cost <= 480:
            tags.append(tag)
            used += cost
    return {"snippet": {"title": title, "description": description, "tags": tags, "categoryId": str(y["category"]),
                        "defaultLanguage": y["language"], "defaultAudioLanguage": y["language"]},
            "status": {"privacyStatus": y["privacy"], "selfDeclaredMadeForKids": bool(y["made_for_kids"]),
                       "containsSyntheticMedia": bool(y["altered_content"])}}


def stamp(video: Path) -> list:
    st = video.stat()
    return [st.st_size, int(st.st_mtime)]


# ------------------------------------------------------------------ resumable upload

def _received(hdrs: dict) -> int:
    """Bytes the server holds, from a 308's Range header ('bytes=0-1048575')."""
    rng = hdrs.get("range", "")
    return int(rng.rsplit("-", 1)[1]) + 1 if "-" in rng else 0


def _progress(cfg: dict, session: str, size: int) -> tuple[dict | None, int | None]:
    """Ask an upload session where it stands: (finished video, size), (None, bytes held) or (None, None) if lost."""
    st, hdrs, data = _authed(cfg, "PUT", session, {"Content-Length": "0", "Content-Range": f"bytes */{size}"})
    if st in (200, 201):
        return json.loads(data), size
    if st == 308:
        return None, _received(hdrs)
    if st in (400, 404, 410):
        return None, None
    _fail(st, data, "upload")


def upload(cfg: dict, video: Path, body: dict, state_file: Path, log=print, chunk: int | None = None) -> dict:
    """Send the file in pieces. A dropped connection resumes; so does running it again later."""
    size = video.stat().st_size
    if not size:
        raise YouTubeError(f"{video.name} is empty")
    chunk = chunk or max(int(cfg["youtube"]["chunk_mb"] * 1024 * 1024) // STEP, 1) * STEP
    mark = {"stamp": stamp(video), "title": body["snippet"]["title"]}
    session, sent = None, 0
    if state_file.exists():
        old = json.loads(state_file.read_text(encoding="utf-8"))
        if {k: old.get(k) for k in mark} == mark:
            done, at = _progress(cfg, old["session"], size)
            if done:
                state_file.unlink()
                return done
            if at is not None:
                session, sent = old["session"], at
                log(f"picking the upload up again at {sent * 100 // size}%")
    if not session:
        url = cfg["youtube"]["api"].rstrip("/") + "/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
        st, hdrs, data = _authed(cfg, "POST", url, {"Content-Type": "application/json; charset=UTF-8",
                                                    "X-Upload-Content-Length": str(size),
                                                    "X-Upload-Content-Type": "video/*"}, json.dumps(body).encode("utf-8"))
        if st != 200 or "location" not in hdrs:
            _fail(st, data, "starting the upload")
        session = hdrs["location"]
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({**mark, "session": session}), encoding="utf-8")
    t0, first, fails, recheck = time.time(), sent, 0, False
    with open(video, "rb") as f:
        while True:
            try:
                if recheck:
                    done, at = _progress(cfg, session, size)
                    if done:
                        state_file.unlink()
                        return done
                    if at is None:
                        state_file.unlink()
                        raise YouTubeError("YouTube dropped the upload session; run it again to start over")
                    sent, recheck = at, False
                f.seek(sent)
                data = f.read(chunk)
                st, hdrs, resp = _authed(cfg, "PUT", session, {"Content-Length": str(len(data)), "Content-Type": "video/*",
                                                              "Content-Range": f"bytes {sent}-{sent + len(data) - 1}/{size}"},
                                         data, timeout=900)
            except (OSError, http.client.HTTPException) as exc:
                st, hdrs, resp = -1, {}, str(exc).encode()
            if st in (200, 201):
                state_file.unlink()
                return json.loads(resp)
            if st == 308:
                sent, fails = _received(hdrs), 0
                rate = (sent - first) / 1048576 / max(time.time() - t0, 0.001)
                log(f"uploaded {sent * 100 // size}%  ({sent / 1048576:.0f} of {size / 1048576:.0f} MB, {rate:.1f} MB/s)")
                continue
            if st in (-1, 408, 429, 500, 502, 503, 504):
                fails += 1
                if fails >= MAX_TRIES:
                    raise YouTubeError(f"the upload kept failing ({resp[:120].decode('utf-8', 'replace')}); "
                                       "run it again and it continues where it stopped")
                time.sleep(min(RETRY_PAUSE * 2 ** (fails - 1), 60))
                recheck = True
                continue
            if st in (404, 410):
                state_file.unlink()
                raise YouTubeError("YouTube dropped the upload session; run it again to start over")
            _fail(st, resp, "upload")


# ------------------------------------------------------------------ extras on the uploaded video

def set_thumbnail(cfg: dict, video_id: str, image: Path) -> None:
    kind = "image/png" if image.suffix.lower() == ".png" else "image/jpeg"
    call(cfg, "POST", "thumbnails/set", {"videoId": video_id, "uploadType": "media"}, image.read_bytes(),
         {"Content-Type": kind}, upload=True, what="thumbnail")


def add_captions(cfg: dict, video_id: str, srt: Path) -> None:
    edge = "cuttingroom" + secrets.token_hex(8)
    meta = json.dumps({"snippet": {"videoId": video_id, "language": cfg["youtube"]["language"], "name": ""}})
    body = (f"--{edge}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
            f"--{edge}\r\nContent-Type: application/octet-stream\r\n\r\n").encode("utf-8")
    body += srt.read_bytes() + f"\r\n--{edge}--\r\n".encode()
    call(cfg, "POST", "captions", {"part": "snippet", "uploadType": "multipart"}, body,
         {"Content-Type": f"multipart/related; boundary={edge}"}, upload=True, what="captions")


def add_to_playlist(cfg: dict, video_id: str, playlist: str) -> None:
    call(cfg, "POST", "playlistItems", {"part": "snippet"},
         {"snippet": {"playlistId": playlist, "resourceId": {"kind": "youtube#video", "videoId": video_id}}},
         what="playlist")


def playlists(cfg: dict) -> list[tuple[str, str]]:
    out, page = [], ""
    while True:
        q = {"part": "snippet", "mine": "true", "maxResults": "50"}
        if page:
            q["pageToken"] = page
        data = call(cfg, "GET", "playlists", q, what="playlists")
        out += [(it["id"], it["snippet"]["title"]) for it in data.get("items", [])]
        page = data.get("nextPageToken", "")
        if not page:
            return out


# ------------------------------------------------------------------ staging an outbox item

def studio_url(video_id: str) -> str:
    return f"https://studio.youtube.com/video/{video_id}/edit"


def _record(cfg: dict, key: str, record: dict) -> None:
    queue = publish.load_queue(cfg)
    queue[key]["youtube"] = record
    if queue[key]["status"] == "ready":
        queue[key]["status"] = "staged"
    publish.save_queue(cfg, queue)


def stage(cfg: dict, key: str, log=print, again: bool = False, chunk: int | None = None) -> dict:
    """Upload one outbox item as a private draft, then add its thumbnail, captions and playlist."""
    item = publish.load_queue(cfg).get(key)
    if not item:
        raise YouTubeError(f"no outbox item '{key}'")
    if item["status"] == "skipped":
        raise YouTubeError(f"'{item['title']}' is set aside as not to be posted: bring it back first")
    folder = Path(item["folder"])
    video = folder / item["video"]
    if not video.exists():
        raise YouTubeError(f"{video.name} is missing: render it again")
    up = item.get("youtube")
    if not again:
        if item["status"] == "posted":
            raise YouTubeError(f"'{item['title']}' is marked as posted")
        if up and not up.get("gone"):
            raise YouTubeError(f"'{item['title']}' is already on YouTube ({studio_url(up['id'])}); "
                               "--again uploads a second copy")
    y = cfg["youtube"]
    body = video_body(cfg, publish.post_fields(folder))
    title, mark = body["snippet"]["title"], stamp(video)
    log(f"staging '{title}' on {status(cfg)['channel'] or 'YouTube'} as {y['privacy']}  "
        f"({video.stat().st_size / 1048576:.0f} MB)")
    work = cfg["paths"]["library"] / item["rec"] / "work" / key.split("/", 1)[-1]
    res = upload(cfg, video, body, work / "upload.json", log, chunk)
    vid = res["id"]
    got = (res.get("status") or {}).get("privacyStatus", y["privacy"])
    record = {"id": vid, "privacy": got, "staged": datetime.now().isoformat(timespec="seconds"),
              "stamp": mark, "title": title, "done": [], "notes": []}
    _record(cfg, key, record)             # the upload is on record before anything else can fail
    if got not in ALLOWED_PRIVACY:
        record["notes"].append(f"YouTube reports this video as {got}, not {y['privacy']}: check it in Studio")
    thumb = next((folder / n for n in ("thumbnail.jpg", "thumbnail.jpeg", "thumbnail.png") if (folder / n).exists()), None)
    extras = [("thumbnail", thumb, lambda: set_thumbnail(cfg, vid, thumb)),
              ("captions", y["captions"] and (folder / "captions.srt").exists(),
               lambda: add_captions(cfg, vid, folder / "captions.srt")),
              ("playlist", y["playlists"].get(item["kind"]),
               lambda: add_to_playlist(cfg, vid, y["playlists"][item["kind"]]))]
    for name, wanted, do in extras:
        if not wanted:
            continue
        try:
            do()
            record["done"].append(name)
        except (YouTubeError, OSError, http.client.HTTPException) as exc:
            hint = " (custom thumbnails need a phone-verified channel)" if name == "thumbnail" else ""
            record["notes"].append(f"{name} not added: {exc}{hint}")
    _record(cfg, key, record)
    for note in record["notes"]:
        log("  note: " + note)
    log(f"staged as {got}" + (", with " + ", ".join(record["done"]) if record["done"] else "") + f": {studio_url(vid)}")
    return record


def sync(cfg: dict, log=print) -> dict:
    """Read back what became of staged videos: published ones are ticked off as posted."""
    queue = publish.load_queue(cfg)
    ids = [v["youtube"]["id"] for v in queue.values() if v.get("youtube") and not v["youtube"].get("gone")]
    found: dict = {}
    for i in range(0, len(ids), 50):
        data = call(cfg, "GET", "videos", {"part": "status", "id": ",".join(ids[i:i + 50])}, what="checking YouTube")
        found.update({it["id"]: it["status"] for it in data.get("items", [])})
    queue = publish.load_queue(cfg)
    counts = {"posted": 0, "waiting": 0, "gone": 0}
    for v in queue.values():
        up = v.get("youtube")
        if not up or up.get("gone") or up["id"] not in ids:
            continue
        st = found.get(up["id"])
        if st is None:
            up["gone"] = True
            if v["status"] == "staged":
                v["status"] = "ready"
            counts["gone"] += 1
            log(f"no longer on YouTube: {v['title']}")
            continue
        up["privacy"] = st.get("privacyStatus", up["privacy"])
        up["publish_at"] = st.get("publishAt")
        if up["privacy"] == "public":
            if v["status"] != "posted":
                v["status"], v["posted"] = "posted", datetime.now().isoformat(timespec="seconds")
                counts["posted"] += 1
                log(f"published: {v['title']}")
        elif v["status"] != "skipped":      # a set-aside item's draft is not waiting on anyone
            counts["waiting"] += 1
    publish.save_queue(cfg, queue)
    log(f"YouTube: {counts['posted']} newly published, {counts['waiting']} still waiting on you"
        + (f", {counts['gone']} removed" if counts["gone"] else ""))
    return counts
