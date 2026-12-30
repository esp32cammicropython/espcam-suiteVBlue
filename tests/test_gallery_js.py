"""Gallery page: the in-browser MJPEG player's JavaScript and the AVI layout
it relies on.

The browser cannot play MJPEG-in-AVI, so /gallery ships a small JavaScript
player that splits the file into JPEG frames (RIFF walk for .avi, SOI/EOI
marker scan for .mjpeg). These tests

1. extract that script from the rendered page and check it has the required
   pieces (functions, fetch, avih/00dc/movi parsing, Play/Pause, frame
   counter, VLC download link, error handling) and stays compact (< 120 lines),
2. run the Python mirror of the AVI walk (esp32cam.avi.avi_frames) over a file
   produced by AviWriter with 5 frames and assert 5 complete JPEGs with
   SOI/EOI -- i.e. the exact format the JavaScript depends on,
3. apply the same SOI/EOI fallback split the script uses to raw .mjpeg bytes.

Run from the repo root:  python -m unittest tests.test_gallery_js -v
"""
import os
import re
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(_ROOT, "lib"), _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import esp32cam.httpd_async as async_httpd   # noqa: E402
from esp32cam.avi import AviWriter, avi_frames, avi_info  # noqa: E402
from tests.test_avi import fake_jpeg          # noqa: E402


def _rendered_page():
    """The gallery page as served for a mixed jpg/avi/mjpeg gallery."""
    server = async_httpd.AsyncHTTPServer()
    files = [("snapshot_20251230-120001.jpg", 2048, 1767091201, "2025-12-30 12:00:01"),
             ("video_20251230-115901.avi", 40960, 1767091141, "2025-12-30 11:59:01"),
             ("video_20251230-115501.mjpeg", 8192, 1767090901, "2025-12-30 11:55:01")]
    server._gallery_cache = (0, files)
    return server._gallery_html(files, 60)


def _player_script(html):
    match = re.search(r'<script id="mjpeg-player">(.*?)</script>', html, re.S)
    assert match, "player script missing from the gallery page"
    return match.group(1)


class TestPlayerScript(unittest.TestCase):
    def setUp(self):
        self.js = _player_script(_rendered_page())

    def test_script_is_extracted_from_the_page(self):
        self.assertIn("openPlayer", self.js)
        self.assertIn("fetch(", self.js)

    def test_required_functions_exist(self):
        for name in ("aviFrames", "splitMjpeg", "openPlayer", "togglePlay",
                     "closePlayer", "showFrame", "step", "del", "deleteAll"):
            self.assertRegex(self.js, r"function %s\(" % name, name)

    def test_avi_parsing_reads_header_and_movi_chunks(self):
        # dwMicroSecPerFrame lives in 'avih'; frames are the '00dc' chunks
        # of 'LIST movi'; the idx1 index ends the walk.
        for needle in ("avih", "movi", "00dc", "idx1", "RIFF", "AVI "):
            self.assertIn(needle, self.js)
        self.assertRegex(self.js, r"subarray\(")

    def test_mjpeg_fallback_splits_on_soi_eoi(self):
        self.assertIn("0xD8", self.js)
        self.assertIn("0xD9", self.js)

    def test_playback_controls(self):
        self.assertIn("setInterval", self.js)
        self.assertIn("clearInterval", self.js)
        self.assertIn("p-frame", self.js)             # frame counter element
        self.assertIn("p-toggle", self.js)            # Play/Pause button
        self.assertIn("/gallery/download?name=", self.js)   # Download for VLC
        self.assertIn("encodeURIComponent", self.js)

    def test_raw_mjpeg_defaults_to_5_fps_and_avi_uses_header_rate(self):
        self.assertIn("200000", self.js)              # usec: 5 fps default
        self.assertRegex(self.js, r"info\.usec")

    def test_errors_are_shown_not_thrown(self):
        # malformed data -> try/catch -> message in the status line
        self.assertIn("try", self.js)
        self.assertIn("catch", self.js)
        self.assertIn("p-status", self.js)
        self.assertIn("throw new Error", self.js)

    def test_no_external_libraries(self):
        self.assertNotRegex(self.js, r"<script[^>]+src=")
        self.assertNotIn("http://", self.js)
        self.assertNotIn("https://", self.js)

    def test_script_is_compact(self):
        lines = [l for l in self.js.splitlines() if l.strip()]
        self.assertLess(len(lines), 120, "player script grew to %d lines" % len(lines))

    def test_page_links_thumbnails_and_player(self):
        html = _rendered_page()
        self.assertIn('<img src="/gallery/snapshot_20251230-120001.jpg"', html)
        # JS string literals are HTML-escaped inside the onclick attribute
        self.assertIn('openPlayer(&quot;video_20251230-115901.avi&quot;)', html)
        self.assertIn('openPlayer(&quot;video_20251230-115501.mjpeg&quot;)', html)
        self.assertIn("/gallery/download?name=video_20251230-115901.avi", html)
        self.assertIn("confirm(", html)              # delete asks first
        self.assertIn("Refresh", html)
        self.assertIn("Thumbnails / List", html)


class TestAviMirrorMatchesWriter(unittest.TestCase):
    """What aviFrames() does in the browser, avi_frames() does here."""

    def _write(self, n, fps=5, payload=37):
        frames = [fake_jpeg(64, 48, payload + i) for i in range(n)]
        path = os.path.join(tempfile.mkdtemp(), "clip.avi")
        w = AviWriter(path, fps=fps, refresh_s=0)
        w.start()
        for fr in frames:
            w.write_frame(fr)
        w.finalize()
        with open(path, "rb") as fh:
            data = fh.read()
        return frames, data, path

    def test_five_frames_yield_five_complete_jpegs(self):
        frames, data, path = self._write(5)
        out, usec = avi_frames(data)
        self.assertEqual(len(out), 5)
        self.assertEqual(out, frames, "frames come back byte for byte")
        for fr in out:
            self.assertTrue(fr.startswith(b"\xff\xd8"), "SOI")
            self.assertTrue(fr.endswith(b"\xff\xd9"), "EOI")
        self.assertEqual(usec, 200000, "avih dwMicroSecPerFrame for 5 fps")
        self.assertEqual(avi_info(path)["frames"], 5)

    def test_odd_sized_frames_are_padded_in_the_file_only(self):
        frames, data, _ = self._write(4, fps=10, payload=33)   # 33 -> odd sizes
        out, usec = avi_frames(data)
        self.assertEqual(out, frames)
        self.assertEqual(usec, 100000)

    def test_measured_fps_from_finalize_is_in_avih(self):
        frames = [fake_jpeg(64, 48, 30 + i) for i in range(3)]
        path = os.path.join(tempfile.mkdtemp(), "c.avi")
        w = AviWriter(path, fps=5)
        w.start()
        for fr in frames:
            w.write_frame(fr)
        w.elapsed_ms = 1500                       # 3 frames in 1.5 s = 2 fps
        w.finalize(fps=w.measured_fps())
        with open(path, "rb") as fh:
            _out, usec = avi_frames(fh.read())
        self.assertEqual(usec, 500000)

    def test_malformed_input_raises_instead_of_hanging(self):
        for bad in (b"", b"RIFF\x00\x00\x00\x00WAVE",
                    b"RIFF\x00\x00\x00\x00AVI LIST\x00\x00\x00\x00hdrl"):
            with self.assertRaises(ValueError):
                avi_frames(bad)

    def test_soi_eoi_fallback_on_raw_mjpeg(self):
        frames = [fake_jpeg(64, 48, 40 + i) for i in range(5)]
        raw = b"".join(frames)                       # .mjpeg = frames back to back
        split, pos = [], 0
        while True:
            s = raw.find(b"\xff\xd8", pos)
            e = raw.find(b"\xff\xd9", s + 2) if s >= 0 else -1
            if s < 0 or e < 0:
                break
            split.append(raw[s:e + 2])
            pos = e + 2
        self.assertEqual(split, frames)


def _has_node():
    try:
        import shutil
        return shutil.which("node") is not None
    except Exception:
        return False


@unittest.skipUnless(_has_node(), "node.js not available to execute the page's JavaScript")
class TestPlayerJavaScriptRuns(unittest.TestCase):
    """Execute the REAL parser functions from the page in node.js against
    files produced by AviWriter -- the strongest guarantee that what the
    browser will do matches what the firmware writes."""

    @classmethod
    def setUpClass(cls):
        import shutil
        import subprocess
        cls.tmp = tempfile.mkdtemp()
        js = _player_script(_rendered_page())
        start = js.index("function u32(")
        end = js.index("function setStatus(")
        parsers = js[start:end]
        harness = parsers + """
var fs = require('fs');
var b = new Uint8Array(fs.readFileSync(process.argv[2]));
var mode = process.argv[3];
try {
  if (mode === 'avi') { var r = aviFrames(b); console.log(JSON.stringify({ok: true, usec: r.usec, sizes: r.frames.map(function (f) { return f.length; }), soi: r.frames.every(function (f) { return f[0] === 0xFF && f[1] === 0xD8 && f[f.length - 2] === 0xFF && f[f.length - 1] === 0xD9; })})); }
  else { var fr = splitMjpeg(b); console.log(JSON.stringify({ok: true, sizes: fr.map(function (f) { return f.length; })})); }
} catch (e) { console.log(JSON.stringify({ok: false, error: String(e && e.message || e)})); }
"""
        cls.harness = os.path.join(cls.tmp, "parser.js")
        with open(cls.harness, "w", encoding="utf-8") as fh:
            fh.write(harness)
        cls.node = shutil.which("node")

    def _run(self, data, mode):
        import json
        import subprocess
        path = os.path.join(self.tmp, "input.bin")
        with open(path, "wb") as fh:
            fh.write(data)
        out = subprocess.run([self.node, self.harness, path, mode],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_avi_written_by_firmware_splits_in_the_browser_logic(self):
        frames = [fake_jpeg(80, 60, 25 + 7 * i) for i in range(5)]   # odd+even sizes
        path = os.path.join(self.tmp, "clip.avi")
        w = AviWriter(path, fps=5, refresh_s=0)
        w.start()
        for fr in frames:
            w.write_frame(fr)
        w.finalize()
        with open(path, "rb") as fh:
            data = fh.read()
        res = self._run(data, "avi")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["sizes"], [len(f) for f in frames])
        self.assertTrue(res["soi"], "every frame starts with SOI and ends with EOI")
        self.assertEqual(res["usec"], 200000)
        py_frames, py_usec = avi_frames(data)
        self.assertEqual([len(f) for f in py_frames], res["sizes"])
        self.assertEqual(py_usec, res["usec"])

    def test_measured_frame_rate_is_read_from_avih(self):
        frames = [fake_jpeg(80, 60, 30) for _ in range(4)]
        path = os.path.join(self.tmp, "measured.avi")
        w = AviWriter(path, fps=5)
        w.start()
        for fr in frames:
            w.write_frame(fr)
        w.elapsed_ms = 2000                       # 4 frames / 2 s = 2 fps
        w.finalize(fps=w.measured_fps())
        with open(path, "rb") as fh:
            data = fh.read()
        res = self._run(data, "avi")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["usec"], 500000)

    def test_raw_mjpeg_marker_split(self):
        frames = [fake_jpeg(80, 60, 40 + i) for i in range(6)]
        res = self._run(b"".join(frames), "mjpeg")
        self.assertEqual(res["sizes"], [len(f) for f in frames])

    def test_garbage_raises_an_error_message(self):
        res = self._run(b"not an avi at all" * 10, "avi")
        self.assertFalse(res["ok"])
        self.assertIn("error", res)


if __name__ == "__main__":
    unittest.main()
