"""Tests for the video chat methods.

Run with: python -m unittest discover -s tests
"""

import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from pedra import Pedra, PedraAPIError

CHAT = {
    "videoChatId": "c1",
    "propertyId": "p1",
    "appUrl": "https://app.pedra.ai/?projectId=p1",
    "status": "processing",
    "stage": "start",
    "etaSeconds": 200,
    "videoUrl": None,
    "lastReply": None,
    "proposals": [],
    "creditsForNextChange": 10,
    "versions": [],
    "messages": [],
}


class FakeResponse:
    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text.encode("utf-8")

    def getcode(self):
        return 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def patch_sequence(bodies):
    calls = []

    def fake_urlopen(request, timeout=None, context=None):
        calls.append({"url": request.full_url, "body": json.loads(request.data.decode("utf-8"))})
        return FakeResponse(json.dumps(bodies[min(len(calls), len(bodies)) - 1]))

    return mock.patch("urllib.request.urlopen", fake_urlopen), calls


class VideoChatTests(unittest.TestCase):
    def test_create_sends_camelcased_material(self):
        patcher, calls = patch_sequence([CHAT])
        with patcher:
            chat = Pedra("k").create_video_chat(
                message="Reel, upbeat", video_urls=["https://v/1.mp4"], property_name="Mayor 3"
            )
        self.assertEqual(calls[0]["url"], "https://app.pedra.ai/api/create_video_chat")
        self.assertEqual(
            calls[0]["body"],
            {"apiKey": "k", "message": "Reel, upbeat", "videoUrls": ["https://v/1.mp4"], "propertyName": "Mayor 3"},
        )
        self.assertEqual(chat.video_chat_id, "c1")
        self.assertEqual(chat.status, "processing")
        self.assertEqual(chat.eta_seconds, 200)

    def test_send_get_confirm_restore_hit_their_endpoints(self):
        patcher, calls = patch_sequence([{**CHAT, "status": "ready", "proposalCredits": 12}])
        with patcher:
            pedra = Pedra("k")
            pedra.send_video_chat_message("c1", message="shorter")
            pedra.get_video_chat("c1", wait_seconds=10)
            confirmed = pedra.confirm_video_chat_proposal("c1", "pr1")
            pedra.restore_video_chat_version("c1", "v1")
        self.assertEqual(
            [(c["url"].replace("https://app.pedra.ai/api", ""), c["body"]) for c in calls],
            [
                ("/video_chat_message", {"apiKey": "k", "videoChatId": "c1", "message": "shorter"}),
                ("/video_chat_status", {"apiKey": "k", "videoChatId": "c1", "waitSeconds": 10}),
                ("/video_chat_confirm", {"apiKey": "k", "videoChatId": "c1", "proposalId": "pr1"}),
                ("/video_chat_restore", {"apiKey": "k", "videoChatId": "c1", "versionId": "v1"}),
            ],
        )
        self.assertEqual(confirmed.proposal_credits, 12)

    def test_wait_long_polls_until_not_processing(self):
        ready = {**CHAT, "status": "ready", "videoUrl": "https://r.mp4", "lastReply": "Here it is"}
        patcher, calls = patch_sequence([CHAT, CHAT, ready])
        with patcher:
            chat = Pedra("k").wait_for_video_chat("c1")
        self.assertEqual(chat.status, "ready")
        self.assertEqual(chat.last_reply, "Here it is")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c["body"]["waitSeconds"] == 45 for c in calls))


class _Handler(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *args):
        pass

    def _reply(self, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(("POST", self.path, data))
        port = self.server.server_address[1]
        if self.path == "/api/create_upload_link":
            return self._reply({"uploadUrl": f"http://127.0.0.1:{port}/upload/tok?lang=es", "propertyId": "p1", "type": "video"})
        if self.path == "/upload/tok/presign":
            ext = "mov" if data["contentType"] == "video/quicktime" else "mp4"
            key = f"chat-uploads/k{len(type(self).seen)}.{ext}"
            return self._reply({"imageId": key, "putUrl": f"http://127.0.0.1:{port}/put/{key}"})
        if self.path == "/upload/tok/complete":
            return self._reply({"imageId": data["imageId"], "kind": "video"})
        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        length = int(self.headers["Content-Length"])
        body = self.rfile.read(length)
        type(self).seen.append(("PUT", self.path, (self.headers["Content-Type"], length, len(body))))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class AddLocalVideosTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pedra-videos-")
        _Handler.seen = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _file(self, name, size):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as fh:
            fh.write(b"\x01" * size)
        return path

    def test_streams_each_file_through_a_video_upload_link_in_order(self):
        a = self._file("a.MOV", 3000)
        bad = self._file("notes.txt", 10)
        b = self._file("b.mp4", 5000)
        port = self.server.server_address[1]
        pedra = Pedra("k", base_url=f"http://127.0.0.1:{port}/api")
        res = pedra.add_local_videos("p1", [a, bad, b])

        self.assertEqual([x["path"] for x in res.added], [a, b])
        self.assertEqual([x["path"] for x in res.failed], [bad])
        link = [s for s in _Handler.seen if s[1] == "/api/create_upload_link"]
        self.assertEqual(link[0][2], {"apiKey": "k", "propertyId": "p1", "type": "video"})
        puts = [s[2] for s in _Handler.seen if s[0] == "PUT"]
        self.assertEqual(puts, [("video/quicktime", 3000, 3000), ("video/mp4", 5000, 5000)])
        completes = [s[2] for s in _Handler.seen if s[1] == "/upload/tok/complete"]
        self.assertEqual([(c["name"], c["order"]) for c in completes], [("a.MOV", 0), ("b.mp4", 2)])

    def test_a_refused_presign_is_reported_not_raised(self):
        a = self._file("a.mp4", 10)

        def refuse(page, action, body):
            raise PedraAPIError("Daily upload limit reached", status=429, body=None)

        port = self.server.server_address[1]
        pedra = Pedra("k", base_url=f"http://127.0.0.1:{port}/api")
        with mock.patch.object(pedra, "_upload_page", refuse):
            res = pedra.add_local_videos("p1", [a])
        self.assertEqual(res.added, [])
        self.assertIn("Daily upload limit", res.failed[0]["error"])


if __name__ == "__main__":
    unittest.main()
