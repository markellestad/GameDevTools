"""A stand-in for Google's sign-in and the YouTube Data API, for tests and for trying the app.

It speaks the parts of the protocol Cutting Room uses: the consent redirect, the token
endpoint, resumable video upload (with optional dropped pieces), thumbnails, captions,
playlist items, and reading visibility back. Nothing leaves this machine.

    python tests/fake_youtube.py --port 8799 --secret <where to write a client file>
"""
from __future__ import annotations

import argparse
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeYouTube:
    def __init__(self, port: int = 0, fail_puts: tuple = (), channel: str = "Test Channel") -> None:
        self.videos: dict = {}        # id -> {"body", "bytes", "status", "thumbnail", "captions", "playlists"}
        self.sessions: dict = {}      # upload id -> {"body", "size", "data"}
        self.fail_puts = list(fail_puts)   # numbers of the piece uploads to drop (1-based), each once
        self.puts = 0
        self.calls: list = []         # (method, path) of every request
        self.refreshes = 0
        self.channel = channel
        self.valid_tokens = {"access-1"}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def _send(self, status: int, data=None, headers: dict | None = None) -> None:
                body = b"" if data is None else data if isinstance(data, bytes) else json.dumps(data).encode()
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _err(self, status: int, reason: str, message: str = "") -> None:
                self._send(status, {"error": {"code": status, "message": message or reason, "errors": [{"reason": reason}]}})

            def _go(self) -> None:
                url = urllib.parse.urlsplit(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
                fake.calls.append((self.command, url.path))
                path = url.path

                if path == "/auth":                       # the consent page: agrees at once
                    back = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "code-1", "state": q["state"]})
                    self._send(302, headers={"Location": back})
                    return
                if path == "/token":
                    form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
                    if form.get("grant_type") == "authorization_code" and form.get("code") == "code-1" and form.get("code_verifier"):
                        self._send(200, {"access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600})
                    elif form.get("grant_type") == "refresh_token" and form.get("refresh_token") == "refresh-1":
                        fake.refreshes += 1
                        token = f"access-r{fake.refreshes}"
                        fake.valid_tokens.add(token)
                        self._send(200, {"access_token": token, "expires_in": 3600})
                    else:
                        self._send(400, {"error": "invalid_grant", "error_description": "bad token"})
                    return
                if self.headers.get("Authorization", "")[7:] not in fake.valid_tokens:
                    self._err(401, "authError", "Invalid Credentials")
                    return

                if path == "/youtube/v3/channels":
                    self._send(200, {"items": [{"id": "UC-test", "snippet": {"title": fake.channel}}]})
                elif path == "/upload/youtube/v3/videos" and self.command == "POST":
                    sid = f"s{len(fake.sessions) + 1}"
                    fake.sessions[sid] = {"body": json.loads(raw), "size": int(self.headers["X-Upload-Content-Length"]),
                                          "data": bytearray()}
                    host = self.headers["Host"]
                    self._send(200, headers={"Location": f"http://{host}/upload/youtube/v3/videos?upload_id={sid}"})
                elif path == "/upload/youtube/v3/videos" and self.command == "PUT":
                    s = fake.sessions.get(q.get("upload_id", ""))
                    if s is None:
                        self._err(404, "notFound")
                        return
                    rng = self.headers.get("Content-Range", "")
                    if not rng.startswith("bytes */"):
                        fake.puts += 1
                        if fake.puts in fake.fail_puts:   # a piece that never arrived
                            self._err(503, "backendError")
                            return
                        start = int(rng.split(" ")[1].split("-")[0])
                        if start != len(s["data"]):
                            self._err(400, "badRange", f"expected byte {len(s['data'])}")
                            return
                        s["data"] += raw
                    if len(s["data"]) >= s["size"]:
                        vid = s.setdefault("video", f"vid{len(fake.videos) + 1}")
                        fake.videos.setdefault(vid, {"body": s["body"], "bytes": bytes(s["data"]),
                                                     "status": dict(s["body"]["status"]), "thumbnail": None,
                                                     "captions": None, "playlists": []})
                        self._send(200, {"id": vid, "status": fake.videos[vid]["status"]})
                    else:
                        held = {"Range": f"bytes=0-{len(s['data']) - 1}"} if s["data"] else {}
                        self._send(308, headers=held)
                elif path == "/upload/youtube/v3/thumbnails/set":
                    if q.get("videoId") not in fake.videos:
                        self._err(404, "videoNotFound")
                        return
                    fake.videos[q["videoId"]]["thumbnail"] = raw
                    self._send(200, {"items": []})
                elif path == "/upload/youtube/v3/captions":
                    edge = self.headers["Content-Type"].split("boundary=")[1].encode()
                    parts = raw.split(b"--" + edge)
                    meta = json.loads(parts[1].split(b"\r\n\r\n", 1)[1])
                    text = parts[2].split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
                    fake.videos[meta["snippet"]["videoId"]]["captions"] = {"language": meta["snippet"]["language"], "text": text}
                    self._send(200, {"id": "cap1"})
                elif path == "/youtube/v3/playlistItems":
                    body = json.loads(raw)["snippet"]
                    fake.videos[body["resourceId"]["videoId"]]["playlists"].append(body["playlistId"])
                    self._send(200, {"id": "pli1"})
                elif path == "/youtube/v3/playlists":
                    self._send(200, {"items": [{"id": "PL-devlogs", "snippet": {"title": "Devlogs"}}]})
                elif path == "/youtube/v3/videos" and self.command == "GET":
                    ids = q.get("id", "").split(",")
                    self._send(200, {"items": [{"id": i, "status": fake.videos[i]["status"]} for i in ids if i in fake.videos]})
                else:
                    self._err(404, "notFound", path)

            do_GET = do_POST = do_PUT = _go

        self.server = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def client_file(self) -> dict:
        return {"installed": {"client_id": "test-client", "client_secret": "test-secret",
                              "auth_uri": self.base + "/auth", "token_uri": self.base + "/token"}}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--secret", help="write a client file that points at this server")
    args = ap.parse_args()
    fake = FakeYouTube(args.port)
    if args.secret:
        with open(args.secret, "w", encoding="utf-8") as f:
            json.dump(fake.client_file(), f)
    print(f"fake YouTube at {fake.base}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
