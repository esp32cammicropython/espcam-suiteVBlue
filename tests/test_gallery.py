"""Gallery listing: 3 s cache, ?limit=, size from os.ilistdir where the
firmware provides it, timestamps from the suite's file names (no os.stat per
file), thumbnails for .jpg and Play tiles for videos, cache cleared on delete.

Run from the repo root:  python -m unittest tests.test_gallery -v
"""
import asyncio
import calendar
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
from esp32cam.sd import SDManager             # noqa: E402


class FakeWriter:
    def __init__(self):
        self.chunks = []

    def write(self, data):
        self.chunks.append(bytes(data))

    async def drain(self):
        pass

    def value(self):
        return b"".join(self.chunks)


class FakeSD:
    """Only what the gallery code needs from SDManager."""

    def __init__(self, gallery_dir):
        self.gallery_dir = gallery_dir
        self.mounts = 0

    def mount(self):
        self.mounts += 1
        return True

    def is_mounted(self):
        return True


class FakeClock:
    def __init__(self):
        self.now = 1_000_000

    def __call__(self):
        return self.now


class GalleryTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.server = async_httpd.AsyncHTTPServer()
        self.sd = FakeSD(self.dir)
        self.server._sd = self.sd                 # skips SDManager/machine
        self.server._gallery_cache = None
        self.clock = FakeClock()
        self._saved_ticks = async_httpd._ticks_ms
        async_httpd._ticks_ms = self.clock

    def tearDown(self):
        async_httpd._ticks_ms = self._saved_ticks
        async_httpd._ILISTDIR_SIZE_IDX = None

    def _touch(self, name, size=100):
        with open(os.path.join(self.dir, name), "wb") as fh:
            fh.write(b"x" * size)
        return os.path.join(self.dir, name)


class TestListing(GalleryTestCase):
    def test_newest_first_with_size_and_name_timestamp(self):
        self._touch("snapshot_20251230-120001.jpg", 1234)
        self._touch("video_20251230-115901.avi", 4096)
        self._touch("doorbell_20251230-120500.jpg", 99)
        files = self.server._gallery_files()
        self.assertEqual([f[0] for f in files],
                         ["doorbell_20251230-120500.jpg", "snapshot_20251230-120001.jpg",
                          "video_20251230-115901.avi"])
        self.assertEqual(files[1][1], 1234)
        self.assertEqual(files[1][3], "2025-12-30 12:00:01")
        self.assertEqual(files[1][2], calendar.timegm((2025, 12, 30, 12, 0, 1)))
        self.assertEqual(self.sd.mounts, 0, "mounted SDManager is reused, not re-mounted")

    def test_sidecars_and_dotfiles_are_not_listed(self):
        self._touch("video_20251230-115901.txt")
        self._touch(".hidden.jpg")
        self._touch("keep.jpg")
        names = [f[0] for f in self.server._gallery_files()]
        self.assertEqual(names, ["keep.jpg"])

    def test_cached_for_three_seconds_then_rescanned(self):
        self._touch("a_20251230-120001.jpg")
        first = self.server._gallery_files()
        self._touch("b_20251230-120002.jpg")
        with mock.patch.object(self.server, "_scan_gallery",
                               wraps=self.server._scan_gallery) as scan:
            self.clock.now += 2900
            self.assertEqual(self.server._gallery_files(), first, "served from cache")
            self.assertEqual(scan.call_count, 0)
            self.clock.now += 200                       # 3.1 s since the scan
            again = self.server._gallery_files()
            self.assertEqual(scan.call_count, 1)
        self.assertEqual(again[0][0], "b_20251230-120002.jpg")
        # the same list object while cached: slicing costs nothing extra
        self.assertIs(self.server._gallery_files(), again)

    def test_delete_invalidates_the_cache(self):
        path = self._touch("a_20251230-120001.jpg")
        self.server._gallery_files()
        self.assertIsNotNone(self.server._gallery_cache)
        self.assertTrue(self.server._delete_gallery_file("a_20251230-120001.jpg"))
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(self.server._gallery_cache)
        self.assertEqual(self.server._gallery_files(), [])

    def test_foreign_file_name_falls_back_to_stat(self):
        path = self._touch("holiday pic & fun.JPG", 777)
        os.utime(path, (1767090000, 1767090000))
        files = self.server._gallery_files()
        self.assertEqual(files[0][:3], ("holiday pic & fun.JPG", 777, 1767090000))
        self.assertEqual(files[0][3], self.server._fmt_time(1767090000))
        self.assertEqual(files[0][3][:10], time.strftime("%Y-%m-%d", time.localtime(1767090000)))

    def test_unavailable_sd_is_none_not_a_crash(self):
        self.server._sd = None
        with mock.patch.object(SDManager, "mount", return_value=False):
            self.assertIsNone(self.server._gallery_files())
            self.assertIsNone(self.server._gallery_files())


class TestLimits(GalleryTestCase):
    def test_sixty_newest_by_default_and_limit_param(self):
        for i in range(70):
            self._touch("snapshot_202512%02d-1200%02d.jpg" % (1 + i // 60, i % 60), 10)
        files = self.server._gallery_files()
        self.assertEqual(len(files), 70)
        self.assertEqual(self.server._limit_from({}), 60)
        self.assertEqual(self.server._limit_from({"limit": "7"}), 7)
        self.assertEqual(self.server._limit_from({"limit": "0"}), 1)
        self.assertEqual(self.server._limit_from({"limit": "99999"}), 500)
        self.assertEqual(self.server._limit_from({"limit": "abc"}), 60)
        html = self.server._gallery_html(files, self.server._limit_from({}))
        self.assertIn("Showing 60 of 70 files", html)
        self.assertIn('/gallery?limit=120">Show more</a>', html)
        self.assertEqual(html.count('<div class="thumb">'), 60)
        html_all = self.server._gallery_html(files, 70)
        self.assertNotIn("Show more", html_all)
        self.assertEqual(html_all.count('<div class="thumb">'), 70)

    def test_api_gallery_json_shape(self):
        self._touch("a_20251230-120001.jpg", 5)
        writer = FakeWriter()
        asyncio.run(self.server._serve_api_gallery(writer, "/api/gallery?limit=5"))
        body = writer.value().partition(b"\r\n\r\n")[2]
        import json
        data = json.loads(body)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["limit"], 5)
        self.assertEqual(data["files"][0]["name"], "a_20251230-120001.jpg")
        self.assertEqual(data["files"][0]["size"], 5)
        self.assertIn(b"HTTP/1.0 200 OK", writer.value())

    def test_empty_and_unavailable_pages(self):
        html = self.server._gallery_html([], 60)
        self.assertIn("No files saved yet.", html)
        html = self.server._gallery_html(None, 60)
        self.assertIn("SD card not available.", html)


class TestThumbnailsAndEscaping(GalleryTestCase):
    def test_cards_render_thumbnails_and_play_tiles(self):
        files = [("shot_20251230-120001.jpg", 2048, 0, "2025-12-30 12:00:01"),
                 ("clip_20251230-115901.avi", 4096, 0, "2025-12-30 11:59:01"),
                 ("raw_20251230-115501.mjpeg", 10, 0, "2025-12-30 11:55:01")]
        html = self.server._gallery_html(files, 60)
        self.assertIn('<img src="/gallery/shot_20251230-120001.jpg" loading="lazy"', html)
        self.assertIn('href="/gallery/download?name=shot_20251230-120001.jpg" target="_blank"', html)
        self.assertIn('<button onclick="openPlayer(&quot;clip_20251230-115901.avi&quot;)">Play</button>', html)
        self.assertIn('<button onclick="openPlayer(&quot;raw_20251230-115501.mjpeg&quot;)">Play</button>', html)
        self.assertNotIn("<img", html.split("clip_20251230-115901.avi")[1].split("</div>")[0])
        self.assertEqual(html.count(">Delete</button>"), 3)
        self.assertEqual(html.count(">Download</button>"), 3)

    def test_names_are_url_quoted_html_escaped_and_js_safe(self):
        nasty = 'my "pic" & <clip>.jpg'
        card = self.server._gallery_card(nasty, 1, "2025-12-30 12:00:01")
        self.assertIn('src="/gallery/my%20%22pic%22%20%26%20%3Cclip%3E.jpg"', card)
        self.assertIn('<p>my &quot;pic&quot; &amp; &lt;clip&gt;.jpg</p>', card)
        self.assertIn('onclick="del(&quot;my \\&quot;pic\\&quot; &amp; &lt;clip&gt;.jpg&quot;)"', card)
        # what the browser hands to del(): a valid JS string literal
        import html as html_mod
        import json
        import re
        attr = re.search(r'onclick="del\((.*?)\)">', card).group(1)
        self.assertEqual(json.loads(html_mod.unescape(attr)), nasty)

    def test_query_and_inline_path_are_percent_decoded(self):
        self.assertEqual(self.server._query("/gallery/download?name=a%20b%26c.jpg&x=1"),
                         {"name": "a b&c.jpg", "x": "1"})
        self.assertEqual(self.server._query("/gallery/download?name=a+b.jpg")["name"], "a b.jpg")
        self.assertEqual(self.server._query("/gallery/download?name=100%")["name"], "100%")
        self.assertEqual(self.server._urlquote("a b&c.jpg"), "a%20b%26c.jpg")
        self.assertEqual(self.server._urlquote("keep-_.~.jpg"), "keep-_.~.jpg")
        target = mock.AsyncMock()
        with mock.patch.object(self.server, "_serve_gallery_file", target):
            asyncio.run(self.server._handle_get(FakeWriter(), "/gallery/my%20pic.jpg"))
        target.assert_awaited_once()
        self.assertEqual(target.await_args.args[1], "my pic.jpg")

    def test_gallery_route_with_query_serves_the_page(self):
        self._touch("a_20251230-120001.jpg")
        writer = FakeWriter()
        asyncio.run(self.server._handle_get(writer, "/gallery?limit=1"))
        self.assertIn(b"Showing 1 of 1 files", writer.value())


class TestIlistdirSizes(GalleryTestCase):
    """MicroPython's os.ilistdir tuples carry the size in a port-specific
    slot; the gallery probes it once and otherwise falls back to os.stat."""

    def test_four_tuple_size_is_free(self):
        async_httpd._ILISTDIR_SIZE_IDX = -1
        self.assertEqual(async_httpd._entry_name_size(("a.jpg", 0x8000, 0, 1234), self.dir),
                         ("a.jpg", 1234))

    def test_three_tuple_with_size_is_detected_by_one_probe(self):
        async_httpd._ILISTDIR_SIZE_IDX = None
        path = self._touch("a_20251230-120001.jpg", 4321)
        st = os.stat(path)
        with mock.patch("os.stat", wraps=os.stat) as stat:
            name, size = async_httpd._entry_name_size(("a_20251230-120001.jpg", 0x8000, st[6]), self.dir)
            self.assertEqual((name, size), ("a_20251230-120001.jpg", 4321))
            self.assertEqual(stat.call_count, 1, "one probe, then no more stat calls")
            self.assertEqual(async_httpd._entry_name_size(("b.jpg", 0x8000, 7), self.dir)[1], 7)
            self.assertEqual(stat.call_count, 1)
        self.assertEqual(async_httpd._ILISTDIR_SIZE_IDX, 2)

    def test_three_tuple_with_inode_means_stat_fallback(self):
        async_httpd._ILISTDIR_SIZE_IDX = None
        path = self._touch("a_20251230-120001.jpg", 4321)
        with mock.patch("os.stat", wraps=os.stat):
            self.assertEqual(async_httpd._entry_name_size(("a_20251230-120001.jpg", 0x8000, 0), self.dir),
                             ("a_20251230-120001.jpg", None))
        self.assertEqual(async_httpd._ILISTDIR_SIZE_IDX, -1)

    def test_empty_file_probe_is_inconclusive_and_retried(self):
        async_httpd._ILISTDIR_SIZE_IDX = None
        path = self._touch("empty_20251230-120001.jpg", 0)
        os.utime(path, None)
        with mock.patch("os.stat", wraps=os.stat):
            self.assertEqual(async_httpd._entry_name_size(("empty_20251230-120001.jpg", 0x8000, 0), self.dir)[1],
                             None)
        self.assertIsNone(async_httpd._ILISTDIR_SIZE_IDX)

    def test_string_entries_and_dirs(self):
        self.assertEqual(async_httpd._entry_name_size("x.jpg"), ("x.jpg", None))
        self.assertEqual(async_httpd._entry_name_size(("d.jpg", 0x4000, 1, 0), self.dir),
                         ("d.jpg", 0))
        self.assertTrue(async_httpd._entry_is_dir(("d", 0x4000, 0)))
        self.assertFalse(async_httpd._entry_is_dir(("f.jpg", 0x8000, 0)))

    def test_listing_with_micro_python_style_tuples_needs_no_stat(self):
        async_httpd._ILISTDIR_SIZE_IDX = 2
        entries = [("b_20251230-120002.avi", 0x8000, 4096),
                   ("a_20251230-120001.jpg", 0x8000, 2048),
                   ("notes.txt", 0x8000, 10)]
        with mock.patch.object(async_httpd, "_ilistdir", lambda d: iter(entries)), \
                mock.patch("os.stat", side_effect=AssertionError("os.stat called")):
            files = self.server._gallery_files()
        self.assertEqual([f[0] for f in files], ["b_20251230-120002.avi", "a_20251230-120001.jpg"])
        self.assertEqual([f[1] for f in files], [4096, 2048])


class TestTimeFromName(unittest.TestCase):
    def test_suite_names_carry_the_creation_time(self):
        epoch, text = async_httpd.AsyncHTTPServer._time_from_name("doorbell_20251230-120500.jpg")
        self.assertEqual(text, "2025-12-30 12:05:00")
        self.assertEqual(calendar.timegm((2025, 12, 30, 12, 5, 0)), epoch)
        self.assertEqual(async_httpd.AsyncHTTPServer._time_from_name("video_20240229-235959.avi")[0],
                         async_httpd.AsyncHTTPServer._time_from_name("x_20240229-235959.mjpeg")[0])
        self.assertEqual(async_httpd.AsyncHTTPServer._time_from_name("x_20240229-235959.mjpeg")[1],
                         "2024-02-29 23:59:59")

    def test_epoch_matches_gmtime_over_a_long_range(self):
        import calendar
        import datetime
        day = datetime.date(1999, 12, 28)
        for _ in range(0, 12000, 37):              # ~32 years, leap years included
            y, m, d = day.year, day.month, day.day
            self.assertEqual(async_httpd._days_from_civil(y, m, d),
                             calendar.timegm((y, m, d, 0, 0, 0)) // 86400, str(day))
            day += datetime.timedelta(days=37)

    def test_foreign_or_invalid_names_give_none(self):
        for name in ("IMG_1234.jpg", "clip.avi", "a_2025-01-01.jpg", "x_20251339999999.jpg",
                     ".jpg", "x_20251232-120000.jpg", "x_20251230-246000.jpg"):
            self.assertIsNone(async_httpd.AsyncHTTPServer._time_from_name(name), name)


if __name__ == "__main__":
    unittest.main()
