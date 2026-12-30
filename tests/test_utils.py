"""Webhook helpers: URL parsing, base64, status interpretation."""

import base64
import os
import socket
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_ROOT, "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import esp32cam.utils as utils  # noqa: E402


class TestParseUrl(unittest.TestCase):
    def test_http_simple(self):
        self.assertEqual(utils.parse_url("http://example.com/webhook"),
                         ("http", "example.com", 80, "/webhook"))

    def test_https_default_port(self):
        self.assertEqual(utils.parse_url("https://hooks.example.org"),
                         ("https", "hooks.example.org", 443, "/"))

    def test_explicit_port(self):
        self.assertEqual(
            utils.parse_url("http://example.com:8080/a/b?c=d"),
            ("http", "example.com", 8080, "/a/b?c=d"))

    def test_rejects_garbage(self):
        for bad in ("ftp://example.com", "example.com/webhook",
                    "http://", "http://[::1]/x", "http://example.com:port",
                    "http:///path"):
            self.assertIsNone(utils.parse_url(bad), bad)


class TestBase64(unittest.TestCase):
    def test_matches_standard(self):
        data = b"\x00\x01\x02JPEGBYTES\xff"
        self.assertEqual(utils.image_to_base64(data),
                         base64.b64encode(data).decode())

    def test_no_trailing_newline(self):
        out = utils.image_to_base64(b"abc")
        self.assertFalse(out.endswith("\n"))


class TestStatusInterpretation(unittest.TestCase):
    def test_2xx_ok(self):
        self.assertTrue(utils._status_is_ok("HTTP/1.1 200 OK\r\n...", "h"))
        self.assertTrue(utils._status_is_ok("HTTP/1.0 204 No Content\r\n", "h"))

    def test_5xx_not_ok(self):
        self.assertFalse(
            utils._status_is_ok("HTTP/1.1 500 Internal Server Error\r\n", "h"))

    def test_garbage_not_ok(self):
        self.assertFalse(utils._status_is_ok("", "h"))
        self.assertFalse(utils._status_is_ok("hello world", "h"))


class TestSendAll(unittest.TestCase):
    def test_large_payload_arrives_complete(self):
        a, b = socket.socketpair()
        payload = b"\xa5" * 60000
        utils._send_all(a, payload)  # the old single send() could truncate
        a.close()
        received = b""
        while True:
            chunk = b.recv(8192)
            if not chunk:
                break
            received += chunk
        b.close()
        self.assertEqual(received, payload)


if __name__ == "__main__":
    unittest.main()
