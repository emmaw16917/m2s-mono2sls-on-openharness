"""Run with the recipe image: stdlib unittest plus its existing Starlette runtime."""
import asyncio
import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hybrid_app import create_app

SCOPE = {"version": 1, "default_action": "retain", "retained_service": "original",
         "routes": [{"id": "clip", "method": "POST", "path": "/predict",
                     "selector": {"body_field": "entries", "encoding": "json",
                                  "allowed_tasks": [["clip", "visual"], ["clip", "textual"]]}}]}


def multipart(fields, file=None):
    boundary = "test-hybrid-boundary"
    parts = []
    for name, value in fields:
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n').encode())
    if file:
        name, data = file
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="photo.bin"'
                      '\r\nContent-Type: application/octet-stream\r\n\r\n').encode() + data + b"\r\n")
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


class HybridTest(unittest.TestCase):
    def setUp(self):
        self.servers, self.records = [], {"migrate": [], "retain": []}
        for destination in self.records:
            records = self.records[destination]
            class Echo(BaseHTTPRequestHandler):
                def do_POST(inner, records=records, destination=destination):
                    body = inner.rfile.read(int(inner.headers.get("Content-Length", "0")))
                    records.append({"body": body, "path": inner.path, "headers": inner.headers})
                    data = destination.encode() + b"|" + body
                    inner.send_response(403 if inner.path.startswith("/denied") else 302 if inner.path.startswith("/redirect") else 200)
                    inner.send_header("Content-Type", "application/octet-stream")
                    inner.send_header("Content-Length", str(len(data)))
                    inner.send_header("Set-Cookie", "a=1")
                    inner.send_header("Set-Cookie", "b=2")
                    inner.send_header("Connection", "X-Hop")
                    inner.send_header("X-Hop", "remove-me")
                    if inner.path.startswith("/redirect"):
                        inner.send_header("Location", "/should-not-follow")
                    inner.end_headers()
                    if inner.command != "HEAD":
                        inner.wfile.write(data)
                do_GET = do_POST
                do_HEAD = do_POST
                def log_message(*args):
                    pass
            server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers.append(server)
        self.app = create_app(SCOPE, *(f"http://127.0.0.1:{s.server_port}" for s in self.servers))

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def request(self, body=b"", content_type="application/octet-stream", path="/predict", method="POST", extra=()):
        raw_path, _, query = path.partition("?")
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": method, "scheme": "http", "path": raw_path,
                 "raw_path": raw_path.encode(), "query_string": query.encode(),
                 "root_path": "", "headers": [(b"host", b"local.test"), (b"content-type", content_type.encode()),
                 (b"content-length", str(len(body)).encode()), *extra],
                 "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 3004)}
        messages = []
        async def call():
            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}
            async def send(message):
                messages.append(message)
            await self.app(scope, receive, send)
        asyncio.run(call())
        start = next(m for m in messages if m["type"] == "http.response.start")
        return start["status"], start["headers"], b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")

    def test_pure_clip_preserves_binary_body_query_and_headers(self):
        entries = json.dumps({"clip": {"visual": {"modelName": "model"}}})
        body, mime = multipart([("entries", entries), ("text", "一杯咖啡")], ("image", bytes(range(256))))
        status, headers, result = self.request(body, mime, "/predict?keep=a%2Fb&keep=c",
                                               extra=[(b"authorization", b"Bearer test-only"),
                                                      (b"connection", b"x-hop"), (b"x-hop", b"remove")])
        self.assertEqual(status, 200)
        self.assertEqual(result, b"migrate|" + body)
        self.assertEqual(len(self.records["retain"]), 0)
        captured = self.records["migrate"][0]
        self.assertEqual(captured["body"], body)
        self.assertEqual(captured["path"], "/predict?keep=a%2Fb&keep=c")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-only")
        self.assertIsNone(captured["headers"].get("X-Hop"))
        self.assertEqual([v for k, v in headers if k.lower() == b"set-cookie"], [b"a=1", b"b=2"])
        self.assertNotIn(b"x-hop", [k.lower() for k, _ in headers])

    def test_retained_requests_are_forwarded_whole(self):
        clip = {"clip": {"textual": {"modelName": "model"}}}
        cases = [{"facial-recognition": {"detection": {"modelName": "face"}}},
                 {"ocr": {"detection": {"modelName": "ocr"}}}, {**clip, "ocr": {}},
                 {"clip": {}}, {"clip": {"visual": None}}, {"future": {}}, {}]
        for value in cases:
            with self.subTest(value=value):
                body, mime = multipart([("entries", json.dumps(value))], ("image", b"\x00\xfftest"))
                self.assertEqual(self.request(body, mime)[2], b"retain|" + body)
        self.assertFalse(self.records["migrate"])

    def test_ambiguous_or_invalid_selector_is_retained(self):
        value = '{"clip":{"textual":{"modelName":"model"}}}'
        bodies = [multipart([("entries", value), ("entries", value)]),
                  multipart([("entries", '{"clip":{},"clip":{"textual":{"modelName":"model"}}}')]),
                  multipart([("entries", "not-json")]),
                  multipart([], ("entries", value.encode())),
                  (b"broken", "multipart/form-data"),
                  (value.encode(), "application/json")]
        for body, mime in bodies:
            with self.subTest(mime=mime, body=body[:45]):
                self.assertEqual(self.request(body, mime)[2], b"retain|" + body)
        self.assertFalse(self.records["migrate"])

    def test_nullable_unused_encoder_still_selects_clip(self):
        body, mime = multipart([("entries", '{"clip":{"visual":null,"textual":{"modelName":"model"}}}')])
        self.assertEqual(self.request(body, mime)[2], b"migrate|" + body)

    def test_upstream_errors_and_redirects_are_not_rewritten_or_followed(self):
        for path, expected in [("/denied", 403), ("/redirect", 302)]:
            status, headers, body = self.request(b"opaque", path=path)
            self.assertEqual(status, expected)
            self.assertEqual(body, b"retain|opaque")
        self.assertEqual(len(self.records["retain"]), 2)

    def test_head_keeps_representation_length_without_a_body(self):
        status, headers, body = self.request(path="/ping", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertIn((b"content-length", b"7"), [(k.lower(), v) for k, v in headers])

    def test_failed_clip_backend_does_not_fall_back_to_original(self):
        with socket.socket() as unavailable:
            unavailable.bind(("127.0.0.1", 0))
            self.app = create_app(SCOPE, f"http://127.0.0.1:{unavailable.getsockname()[1]}",
                                  f"http://127.0.0.1:{self.servers[1].server_port}")
            body, mime = multipart([("entries", '{"clip":{"textual":{"modelName":"model"}}}')])
            self.assertEqual(self.request(body, mime)[0], 502)
        self.assertFalse(self.records["retain"])

    def test_truncated_multipart_returns_to_original(self):
        value = '{"clip":{"textual":{"modelName":"model"}}}'
        for complete, mime in [multipart([("entries", value)], ("image", b"unfinished-image")),
                               multipart([("entries", value), ("entries", value)])]:
            body = complete[:-len(b"--test-hybrid-boundary--\r\n")]
            with self.subTest(body=body[-40:]):
                self.assertEqual(self.request(body, mime)[2], b"retain|" + body)
        self.assertFalse(self.records["migrate"])

    def test_two_active_tasks_remain_one_intact_original_request(self):
        value = {"clip": {"visual": {"modelName": "model"}},
                 "ocr": {"detection": {"modelName": "ocr"}}}
        body, mime = multipart([("entries", json.dumps(value))], ("image", b"\x00same-image\xff"))
        self.assertEqual(self.request(body, mime)[2], b"retain|" + body)
        self.assertEqual(len(self.records["retain"]), 1)
        self.assertEqual(self.records["retain"][0]["body"], body)
        self.assertFalse(self.records["migrate"])


if __name__ == "__main__":
    unittest.main()

