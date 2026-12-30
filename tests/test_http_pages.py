"""HTTP server behavior testable on the host: byte-safe Content-Length,
secret stripping, multipart parsing, async page integrity."""

import asyncio
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_ROOT, "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import esp32cam.httpd as sync_httpd          # noqa: E402
import esp32cam.httpd_async as async_httpd   # noqa: E402


class FakeWriter:
    def __init__(self):
        self.chunks = []

    def write(self, data):
        self.chunks.append(bytes(data))

    async def drain(self):
        pass

    def value(self):
        return b"".join(self.chunks)


class FakeClientSocket:
    def __init__(self):
        self.sent = b""

    def send(self, data):
        self.sent += bytes(data)
        return len(data)


class TestByteSafeContentLength(unittest.TestCase):
    """The v2 bug: Content-Length used len(str); emoji pages got truncated."""

    def test_sync_content_length_helper(self):
        text = "<html>camera ok</html>"
        self.assertEqual(sync_httpd.HTTPServer._content_length(text),
                         len(text.encode("utf-8")))

    def test_sync_status_page_is_ascii_only(self):
        html = sync_httpd._status_page_html("T", "S")
        html.encode("ascii")  # must not raise

    def test_async_send_html_counts_bytes(self):
        server = async_httpd.AsyncHTTPServer()
        writer = FakeWriter()
        html = "ESP32-CAM \U0001F4A8 page"  # contains emoji
        asyncio.run(server._send_html(writer, html))
        raw = writer.value()
        header, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn(b"Content-Length: %d" % len(body), header)
        self.assertEqual(body, html.encode("utf-8"))

    def test_async_send_json_counts_bytes(self):
        server = async_httpd.AsyncHTTPServer()
        writer = FakeWriter()
        asyncio.run(server._send_json(writer, {"msg": "\U0001F50B battery"}))
        raw = writer.value()
        header, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn(b"Content-Length: %d" % len(body), header)

    def test_async_send_response_counts_bytes(self):
        server = async_httpd.AsyncHTTPServer()
        writer = FakeWriter()
        asyncio.run(server._send_response(writer, 503, "mjs\U0001F4A1peg"))
        raw = writer.value()
        header, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn(b"HTTP/1.0 503 Service Unavailable", header)
        self.assertIn(b"Content-Length: %d" % len(body), header)

    def test_async_status_page_completes_with_html_close_tag(self):
        server = async_httpd.AsyncHTTPServer()
        writer = FakeWriter()
        asyncio.run(server._serve_status_page(writer))
        raw = writer.value()
        header, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn(b"Content-Length: %d" % len(body), header)
        self.assertTrue(body.rstrip().endswith(b"</html>"))


class TestSecretStripping(unittest.TestCase):
    def test_strips_passwords(self):
        data = {
            "wifi": {"sta": {"ssid": "home", "password": "hunter2"},
                     "ap": {"ssid": "x", "password": "ap-pass"}},
            "mqtt": {"user": "bob", "password": "mq-pass"},
            "app": {"mode": "video"},
        }
        out = async_httpd.AsyncHTTPServer._strip_secrets(data)
        self.assertEqual(out["wifi"]["sta"]["password"], "")
        self.assertEqual(out["wifi"]["ap"]["password"], "")
        self.assertEqual(out["mqtt"]["password"], "")
        self.assertEqual(out["wifi"]["sta"]["ssid"], "home")   # kept
        self.assertEqual(out["mqtt"]["user"], "bob")           # kept

    def test_tolerates_missing_sections(self):
        out = async_httpd.AsyncHTTPServer._strip_secrets({"app": {}})
        self.assertEqual(out, {"app": {}})


class TestSettingsMerge(unittest.TestCase):
    def test_merge_keeps_unsent_keys(self):
        server = async_httpd.AsyncHTTPServer()
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            import json
            with open(cfg_path, "w") as fh:
                json.dump({"mqtt": {"enabled": True, "client_id": "fixed",
                                    "broker": "old.local"},
                           "webhook": {"enabled": True, "url": "keep.me"}},
                          fh)
            # patch the hardcoded path via monkey-patching builtins.open
            real_open = open

            def fake_open(path, *a, **kw):
                if path == "/config.json":
                    path = cfg_path
                return real_open(path, *a, **kw)

            import builtins
            builtins.open, saved = fake_open, builtins.open
            try:
                server._merge_settings({"mqtt": {"broker": "new.local"}})
            finally:
                builtins.open = saved
            with open(cfg_path) as fh:
                merged = json.load(fh)
        # broker changed...
        self.assertEqual(merged["mqtt"]["broker"], "new.local")
        # ...but everything the form does not send survived (v2 wiped it)
        self.assertTrue(merged["mqtt"]["enabled"])
        self.assertEqual(merged["mqtt"]["client_id"], "fixed")
        self.assertTrue(merged["webhook"]["enabled"])
        self.assertEqual(merged["webhook"]["url"], "keep.me")


class TestMultipartUpload(unittest.TestCase):
    def _body(self, filename, content):
        return (b"--BOUNDARY\r\n"
                b'Content-Disposition: form-data; name="file"; filename="'
                + filename.encode() + b'"\r\n'
                b"Content-Type: application/octet-stream\r\n"
                b"\r\n" + content + b"\r\n--BOUNDARY--\r\n")

    def test_parses_text_file(self):
        body = self._body("config.json", b'{"app": {"mode": "video"}}')
        filename, data = async_httpd.AsyncHTTPServer._parse_multipart(
            body, b"BOUNDARY")
        self.assertEqual(filename, "config.json")
        self.assertEqual(data, b'{"app": {"mode": "video"}}')

    def test_binary_survives(self):
        # the v2 parser decoded as latin-1 and wrote text: JPEGs corrupted
        content = bytes(range(256)) + b"\x00\xffJPEG"
        filename, data = async_httpd.AsyncHTTPServer._parse_multipart(
            self._body("snap.jpg", content), b"BOUNDARY")
        self.assertEqual(filename, "snap.jpg")
        self.assertEqual(data, content)

    def test_missing_filename_is_none_not_crash(self):
        # v2 raised UnboundLocalError here
        body = (b"--BOUNDARY\r\n"
                b"Content-Disposition: form-data; name=\"field\"\r\n"
                b"\r\nvalue\r\n--BOUNDARY--\r\n")
        filename, data = async_httpd.AsyncHTTPServer._parse_multipart(
            body, b"BOUNDARY")
        self.assertIsNone(filename)
        self.assertIsNotNone(data)


class TestSyncServerPages(unittest.TestCase):
    def test_status_page_has_stream_links(self):
        server = sync_httpd.HTTPServer()
        html = server._status_page()
        self.assertIn("/stream", html)
        self.assertIn("/capture", html)
        self.assertIn("/api/diagnostics", html)

    def test_stream_page_embeds_mjpeg(self):
        server = sync_httpd.HTTPServer()
        html = server._stream_page()
        self.assertIn('src="/mjpeg"', html)

    def test_send_html_to_socket_counts_bytes(self):
        server = sync_httpd.HTTPServer()
        sock = FakeClientSocket()
        emoji_html = "ok \U0001F4F7 done"
        server._send_html(sock, emoji_html)
        header, _, body = sock.sent.partition(b"\r\n\r\n")
        self.assertIn(b"Content-Length: %d" % len(body), header)
        self.assertEqual(body, emoji_html.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
