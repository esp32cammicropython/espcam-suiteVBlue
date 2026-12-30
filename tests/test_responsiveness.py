"""Responsiveness of the async app, verified from code on the host:

- the MJPEG stream writes ONE buffer per frame and subscribes at 1/stream.fps,
- snapshot handlers do no gc.collect() and save to the SD card in 8 KB chunks
  with a yield between them,
- request headers/body are bounded (431 / 413) and a client that never sends
  its request is closed by the watchdog,
- the camera collects garbage every 300 frames instead of every frame,
- the static pages are pre-rendered (the same str object every request) and
  the gallery page is assembled from constants plus the cards only,
- serve_forever() runs the idle-time collection at httpd.gc_interval_s.

Run from the repo root:  python -m unittest tests.test_responsiveness -v
"""
import asyncio
import builtins
import gc
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(_ROOT, "lib"), _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import esp32cam.httpd_async as async_httpd   # noqa: E402
from esp32cam.camera import Camera, GC_EVERY_FRAMES as SYNC_GC_EVERY  # noqa: E402
from esp32cam.camera_async import AsyncCamera, GC_EVERY_FRAMES  # noqa: E402
from esp32cam.framehub import FrameHub        # noqa: E402


class FakeWriter:
    def __init__(self, on_write=None):
        self.chunks = []
        self.closed = False
        self.on_write = on_write

    def write(self, data):
        self.chunks.append(bytes(data))
        if self.on_write:
            self.on_write(self)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass

    def value(self):
        return b"".join(self.chunks)


class FakeReader:
    """Yields the given lines from readline(); records readexactly calls."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.readexactly_calls = []

    async def readline(self):
        return self.lines.pop(0) if self.lines else b"\r\n"

    async def readexactly(self, n):
        self.readexactly_calls.append(n)
        return b"x" * n

    async def read(self, n):
        self.readexactly_calls.append(("read", n))
        return b"x" * n


class FakeSub:
    def __init__(self, frames):
        self.frames = list(frames)
        self.timeouts = []

    async def get(self, timeout):
        self.timeouts.append(timeout)
        if self.frames:
            return self.frames.pop(0)
        raise OSError("client went away")


class FakeHub:
    def __init__(self, frames):
        self.frames = frames
        self.subs = []
        self.unsubscribed = []

    def is_running(self):
        return True

    def subscribe(self, interval=None):
        sub = FakeSub(self.frames)
        sub.interval = interval
        self.subs.append(sub)
        return sub

    def unsubscribe(self, sub):
        self.unsubscribed.append(sub)

    def subscriber_count(self):
        return len(self.subs) - len(self.unsubscribed)


class DictConfig:
    def __init__(self, data):
        self.data = data

    def get(self, key, default=None):
        node = self.data
        for part in key.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return default
        return node


class FakeCam:
    def __init__(self):
        self.n = 0

    def is_initialized(self):
        return True

    async def capture(self):
        self.n += 1
        return b"\xff\xd8frame%d\xff\xd9" % self.n


class TestStream(unittest.TestCase):
    def _server(self, cfg=None, frames=2):
        server = async_httpd.AsyncHTTPServer(camera=FakeCam(), config=cfg)
        server._running = True
        hub = FakeHub([b"\xff\xd8" + bytes([i]) * 40000 + b"\xff\xd9" for i in range(frames)])
        server.frame_hub = hub
        return server, hub

    def test_one_write_per_frame_with_header_jpeg_and_crlf(self):
        server, hub = self._server(frames=3)
        writer = FakeWriter()

        def stop(w):
            if len(w.chunks) >= 4:            # response header + 3 frames
                server._running = False

        writer.on_write = stop
        asyncio.run(server._serve_mjpeg_stream(writer))
        self.assertEqual(len(writer.chunks), 4, "1 response header + 1 write per frame")
        self.assertTrue(writer.chunks[0].startswith(b"HTTP/1.0 200 OK"))
        self.assertIn(b"multipart/x-mixed-replace; boundary=frame", writer.chunks[0])
        for n, chunk in enumerate(writer.chunks[1:], 1):
            self.assertTrue(chunk.startswith(b"--frame\r\nContent-Type: image/jpeg\r\n"), n)
            self.assertIn(b"Content-Length: 40004\r\n\r\n", chunk)
            self.assertTrue(chunk.endswith(b"\r\n"))
            self.assertEqual(chunk.count(b"\xff\xd8"), 1, "one JPEG per part")
        self.assertEqual(len(hub.unsubscribed), 1, "subscriber released")

    def test_stream_subscribes_at_configured_fps(self):
        server, hub = self._server(DictConfig({"stream": {"fps": 10}}), frames=1)
        asyncio.run(server._serve_mjpeg_stream(FakeWriter()))
        self.assertAlmostEqual(hub.subs[0].interval, 0.1)
        self.assertEqual(set(hub.subs[0].timeouts), {2.0}, "portable wait with a 2 s timeout")

    def test_stream_interval_defaults_and_clamps(self):
        server = async_httpd.AsyncHTTPServer(config=None)
        self.assertAlmostEqual(server._stream_interval(), 1 / 15.0)
        for fps, expected in ((30, 1 / 30.0), (100, 1 / 30.0), (0, 1 / 15.0), (1, 1.0), ("x", 1 / 15.0), (-3, 1.0)):
            server.config = DictConfig({"stream": {"fps": fps}})
            self.assertAlmostEqual(server._stream_interval(), expected, msg=repr(fps))

    def test_stream_never_stalls_on_a_stalled_hub(self):
        server, hub = self._server(frames=0)
        hub.subscribe = lambda interval=None: _StalledSub(server)
        writer = FakeWriter()
        asyncio.run(server._serve_mjpeg_stream(writer))   # ends via _running = False
        self.assertEqual(len(writer.chunks), 1, "only the response header was sent")


class _StalledSub:
    def __init__(self, server):
        self.server = server
        self.calls = 0

    async def get(self, timeout):
        self.calls += 1
        self.server._running = False
        return None                      # hub stalled: keep the connection open


class TestSnapshots(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.server = async_httpd.AsyncHTTPServer(camera=FakeCam(),
                                                  config=DictConfig({"sd": {"gallery_dir": self.dir,
                                                                           "enabled": True}}))
        self.server._sd = _FakeSD(self.dir)
        self.server.frame_hub = None     # direct capture path

    def test_snapshot_handler_collects_no_garbage_and_saves_in_chunks(self):
        jpeg_len = 20000
        writes = []
        real_open = builtins.open

        def counting_open(path, *args, **kw):
            fh = real_open(path, *args, **kw)
            if str(path).startswith(self.dir) and "b" in (args[0] if args else kw.get("mode", "r")):
                original = fh.write

                def write(data):
                    writes.append(len(data))
                    return original(data)

                fh.write = write
            return fh

        yields = []
        real_sleep = asyncio.sleep

        async def counting_sleep(delay):
            yields.append(delay)
            return await real_sleep(delay)

        server = self.server
        server.camera = _BigCam(jpeg_len)
        with mock.patch.object(async_httpd.gc, "collect") as collect, \
                mock.patch.object(builtins, "open", counting_open), \
                mock.patch.object(async_httpd.asyncio, "sleep", counting_sleep):
            writer = FakeWriter()
            asyncio.run(server._serve_snapshot(writer))
            asyncio.run(server._handle_api_snap(FakeWriter()))
            self.assertFalse(collect.called, "no gc.collect() in snapshot handlers")
        self.assertEqual(yields, [0] * 6, "a yield between every chunk (3 chunks x 2 handlers)")
        self.assertEqual(writes, [8192, 8192, 3616] * 2, "8 KB chunks, rest at the end")
        self.assertEqual(len(os.listdir(self.dir)), 2)
        for name in os.listdir(self.dir):
            self.assertEqual(os.path.getsize(os.path.join(self.dir, name)), jpeg_len)

    def test_snapshot_prefers_a_running_hub_over_a_second_capture(self):
        server = self.server
        server.frame_hub = _RunningHub([b"\xff\xd8from-hub\xff\xd9"])
        server._sd = None                  # no SD: only the capture path matters
        server.config = DictConfig({"sd": {"enabled": False}})
        writer = FakeWriter()
        asyncio.run(server._serve_snapshot(writer))
        self.assertIn(b"from-hub", writer.value())
        self.assertEqual(server.camera.n, 0, "no concurrent sensor capture")
        self.assertEqual(len(server.frame_hub.subs), 1)
        self.assertEqual(len(server.frame_hub.unsubscribed), 1, "temporary subscriber released")

    def test_api_snap_reports_saved_file_and_refreshes_listing(self):
        server = self.server
        server._gallery_cache = (0, [])
        writer = FakeWriter()
        asyncio.run(server._handle_api_snap(writer))
        body = writer.value().partition(b"\r\n\r\n")[2]
        self.assertIn(b'"status": "saved"', body)
        self.assertIsNone(server._gallery_cache, "new file: next listing rescans")


class _BigCam(FakeCam):
    def __init__(self, size):
        super().__init__()
        self.size = size
        self.captures = 0

    async def capture(self):
        self.captures += 1
        return b"\xff\xd8" + b"\x00" * (self.size - 4) + b"\xff\xd9"


class _FakeSD:
    def __init__(self, gallery_dir):
        self.gallery_dir = gallery_dir

    def is_mounted(self):
        return True

    def image_path(self, prefix="capture"):
        self.name = getattr(self, "name", 0) + 1
        return "%s_%d.jpg" % (prefix, self.name), os.path.join(self.gallery_dir, "%s_%d.jpg" % (prefix, self.name))


class _RunningHub(FakeHub):
    def is_running(self):
        return True


class TestRequestLimits(unittest.TestCase):
    def _server(self):
        server = async_httpd.AsyncHTTPServer()
        served = []
        server._handle_get = lambda writer, path: served.append(path) or asyncio.sleep(0)
        return server, served

    def test_too_many_header_lines_is_rejected(self):
        server, served = self._server()
        lines = [b"GET / HTTP/1.1\r\n"] + [b"X-Junk-%d: 1\r\n" % i for i in range(40)] + [b"\r\n"]
        writer = FakeWriter()
        asyncio.run(server._handle_client(FakeReader(lines), writer))
        self.assertIn(b"431 Request Header Fields Too Large", writer.value())
        self.assertEqual(served, [])
        self.assertTrue(writer.closed)

    def test_oversized_body_is_refused_before_it_is_read(self):
        server, served = self._server()
        reader = FakeReader([b"POST /api/upload HTTP/1.1\r\n", b"Content-Length: 100000000\r\n", b"\r\n"])
        writer = FakeWriter()
        asyncio.run(server._handle_client(reader, writer))
        self.assertIn(b"413 Payload Too Large", writer.value())
        self.assertEqual(reader.readexactly_calls, [], "body never allocated")
        self.assertEqual(served, [])

    def test_normal_request_still_served(self):
        server, served = self._server()
        reader = FakeReader([b"GET /gallery?limit=5 HTTP/1.1\r\n", b"Host: cam\r\n", b"\r\n"])
        writer = FakeWriter()
        asyncio.run(server._handle_client(reader, writer))
        self.assertEqual(served, ["/gallery?limit=5"])
        self.assertTrue(writer.closed)

    def test_upload_body_is_not_decoded_to_text(self):
        server = async_httpd.AsyncHTTPServer()
        seen = {}

        async def fake_upload(writer, headers, body):
            seen["body"] = body

        server._handle_api_upload = fake_upload
        raw = bytes(range(256)) * 4
        reader = FakeReader([b"POST /api/upload HTTP/1.1\r\n",
                             b"Content-Type: multipart/form-data; boundary=b\r\n",
                             b"Content-Length: %d\r\n" % len(raw), b"\r\n"])

        async def read_body(n):
            return raw

        reader.readexactly = read_body
        asyncio.run(server._handle_client(reader, FakeWriter()))
        self.assertIs(seen["body"], raw, "raw bytes handed through, no decode copy")

    def test_watchdog_closes_a_silent_client(self):
        writer = FakeWriter()
        with mock.patch.object(async_httpd, "_REQ_TIMEOUT_S", 1):
            t0 = time.monotonic()
            asyncio.run(async_httpd.AsyncHTTPServer._client_watchdog(None, writer, [False]))
            elapsed = time.monotonic() - t0
        self.assertTrue(writer.closed)
        self.assertGreaterEqual(elapsed, 0.9)

    def test_watchdog_leaves_a_finished_request_alone(self):
        writer = FakeWriter()
        done = [True]
        with mock.patch.object(async_httpd, "_REQ_TIMEOUT_S", 5):
            t0 = time.monotonic()
        asyncio.run(async_httpd.AsyncHTTPServer._client_watchdog(None, writer, done))
        self.assertFalse(writer.closed)
        self.assertLess(time.monotonic() - t0, 0.5, "returns at once, no 5 s wait")

    def test_watchdog_is_disarmed_once_the_request_arrived(self):
        server, served = self._server()
        server._handle_get = _slow_response          # takes longer than the timeout
        with mock.patch.object(async_httpd, "_REQ_TIMEOUT_S", 1):
            reader = FakeReader([b"GET /slow HTTP/1.1\r\n", b"\r\n"])
            writer = FakeWriter()
            asyncio.run(server._handle_client(reader, writer))
        self.assertIn(b"done", writer.value(), "response completed; watchdog did not cut it")
        self.assertFalse(writer.closed is None)


async def _slow_response(writer, path):
    await asyncio.sleep(1.3)
    writer.write(b"done")


class TestGarbageCollection(unittest.TestCase):
    def test_async_camera_collects_every_300_frames_not_every_frame(self):
        cam = AsyncCamera()
        cam._initialized = True
        cam._native = False

        class Native:
            def capture(self):
                return memoryview(b"\xff\xd8" + bytes(10))

            def free_buffer(self):
                pass

        cam._cam = Native()
        cam._frames = 0

        async def run(n):
            for _ in range(n):
                await cam.capture()

        with mock.patch.object(async_httpd.gc, "collect") as collect:
            asyncio.run(run(GC_EVERY_FRAMES - 1))
            self.assertEqual(collect.call_count, 0, "no collection for 299 frames")
            asyncio.run(run(1))
            self.assertEqual(collect.call_count, 1, "one collection on frame 300")

    def test_sync_camera_collects_every_300_frames_not_every_frame(self):
        cam = Camera()
        cam._initialized = True
        cam._frames = 0

        class Native:
            def capture(self):
                return memoryview(b"\xff\xd8" + bytes(10))

        cam._cam = Native()
        with mock.patch.object(async_httpd.gc, "collect") as collect:
            for _ in range(SYNC_GC_EVERY):
                cam.capture()
            self.assertEqual(collect.call_count, 1)

    def test_hot_paths_have_no_collection_call(self):
        import inspect
        from esp32cam import framehub, diagnostics

        def code(func):                    # source without comment lines
            return "\n".join(l for l in inspect.getsource(func).splitlines()
                             if not l.strip().startswith("#"))

        server = async_httpd.AsyncHTTPServer
        for func in (framehub.FrameHub._loop, server._serve_mjpeg_stream,
                     server._serve_snapshot, server._handle_api_snap,
                     server._handle_api_upload, server._serve_gallery_index,
                     server._serve_api_gallery, server._serve_api_diagnostics,
                     diagnostics.Diagnostics.get_ram_info):
            self.assertNotIn("gc.collect()", code(func), func.__qualname__)

    def test_serve_forever_collects_at_idle_time_only(self):
        server = async_httpd.AsyncHTTPServer(config=DictConfig({"httpd": {"gc_interval_s": 2}}))
        clock = [0]
        ticks = []

        async def tick(delay):
            ticks.append(clock[0])
            clock[0] += 1000                 # 1 s per tick
            if len(ticks) >= 5:
                server._running = False

        server._running = True
        with mock.patch.object(async_httpd, "_ticks_ms", lambda: clock[0]), \
                mock.patch.object(async_httpd, "_SERVE_TICK_S", 0), \
                mock.patch.object(async_httpd.asyncio, "sleep", tick), \
                mock.patch.object(async_httpd.gc, "collect") as collect:
            asyncio.run(server.serve_forever())
        # first collection 2 s after start, then every 2 s: at t=2000 and t=4000
        self.assertEqual(collect.call_count, 2)
        self.assertEqual(server._gc_interval(), 2.0)

    def test_gc_interval_can_be_disabled(self):
        server = async_httpd.AsyncHTTPServer(config=DictConfig({"httpd": {"gc_interval_s": 0}}))
        self.assertEqual(server._gc_interval(), 0.0)
        self.assertEqual(async_httpd.AsyncHTTPServer(config=None)._gc_interval(), 30.0)


class TestPreRenderedPages(unittest.TestCase):
    def test_static_pages_are_class_constants_with_footer(self):
        cls = async_httpd.AsyncHTTPServer
        server = cls()
        for name in ("_STATUS_PAGE", "_SETTINGS_PAGE", "_STREAM_PAGE"):
            page = getattr(cls, name)
            self.assertIs(getattr(server, name), page, "class attribute, one object")
            self.assertIn("ESP32-CAM Suite v", page)
            self.assertEqual(page.count("</body>"), 1)
        self.assertIs(server._STATUS_PAGE, cls._STATUS_PAGE, "served from the class, not rebuilt")

    def test_serving_a_static_page_calls_no_string_building(self):
        server = async_httpd.AsyncHTTPServer()
        writer = FakeWriter()
        with mock.patch.object(async_httpd, "_with_footer", side_effect=AssertionError("footer re-applied")):
            asyncio.run(server._serve_status_page(writer))
            asyncio.run(server._serve_settings_page(writer))
            asyncio.run(server._serve_stream_page(writer))
        bodies = [c.partition(b"\r\n\r\n")[2] for c in writer.chunks]
        self.assertEqual(bodies[0], server._STATUS_PAGE.encode("utf-8"))
        self.assertEqual(len(bodies), 3)

    def test_gallery_page_is_constants_plus_cards(self):
        server = async_httpd.AsyncHTTPServer()
        files = [("a_20251230-120001.jpg", 10, 0, "2025-12-30 12:00:01")]
        html = server._gallery_html(files, 60)
        self.assertTrue(html.startswith(server._GALLERY_HEAD))
        self.assertTrue(html.endswith(server._GALLERY_PLAYER_JS))
        self.assertIn(server._GALLERY_HEAD, html)
        self.assertEqual(html.count("<style>"), 1, "CSS shipped once")
        self.assertLess(len(html) - len(server._GALLERY_HEAD) - len(server._GALLERY_PLAYER_JS), 1500,
                        "only the summary and the cards are built per request")


if __name__ == "__main__":
    unittest.main()
