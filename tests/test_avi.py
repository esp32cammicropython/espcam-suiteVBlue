"""
Tests for the MJPEG-in-AVI writer (runs on CPython, no hardware needed).

Run from the repo root:  python -m unittest tests.test_avi -v
"""
import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))

from esp32cam.avi import AviWriter, avi_info, jpeg_size  # noqa: E402


def fake_jpeg(width, height, payload_len):
    """A minimal JPEG: SOI, SOF0 (carries the size), SOS, payload, EOI."""
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    sos = b"\xff\xda" + struct.pack(">HB", 8, 1) + b"\x01\x00\x00\x3f\x00"
    payload = bytes((i * 7 + 1) & 0x7F for i in range(payload_len))  # never 0xFF
    return b"\xff\xd8" + sof + sos + payload + b"\xff\xd9"


class TestJpegSize(unittest.TestCase):
    def test_parses_sof(self):
        self.assertEqual(jpeg_size(fake_jpeg(320, 240, 50)), (320, 240))
        self.assertEqual(jpeg_size(fake_jpeg(640, 480, 51)), (640, 480))

    def test_rejects_garbage(self):
        self.assertEqual(jpeg_size(b"not a jpeg"), (0, 0))
        self.assertEqual(jpeg_size(b""), (0, 0))


class TestAviWriter(unittest.TestCase):
    def _write(self, frames, fps, finalize_fps=None, refresh_s=0):
        path = os.path.join(tempfile.mkdtemp(), "test.avi")
        w = AviWriter(path, fps=fps, refresh_s=refresh_s)
        w.start()
        for fr in frames:
            w.write_frame(fr)
        w.finalize(fps=finalize_fps)
        return path, w

    def test_container_structure(self):
        frames = [fake_jpeg(320, 240, 100 + i) for i in range(12)]
        path, w = self._write(frames, fps=5, finalize_fps=4.5)
        info = avi_info(path)
        self.assertTrue(info["riff_ok"])
        self.assertEqual(info["frames"], 12, "chunks in movi")
        self.assertEqual(info["header_frames"], 12, "dwTotalFrames")
        self.assertEqual(info["index"], 1, "idx1 present once")
        self.assertEqual((info["width"], info["height"]), (320, 240))
        self.assertAlmostEqual(info["fps"], 4.5, places=2)
        self.assertAlmostEqual(info["usec_per_frame"], 222222, delta=1)
        self.assertEqual(info["riff_size"] + 8, info["file_size"])
        self.assertEqual(w.frame_count, 12)
        w.elapsed_ms = 2000                      # simulate a 2 s recording
        self.assertAlmostEqual(w.measured_fps(), 6.0, places=2)

    def test_index_offsets_point_at_chunks(self):
        frames = [fake_jpeg(160, 120, 40) for _ in range(5)]
        path, _ = self._write(frames, fps=10)
        with open(path, "rb") as f:
            data = f.read()
        base = data.find(b"movi")
        idx = data.find(b"idx1")
        count = struct.unpack_from("<I", data, idx + 4)[0] // 16
        self.assertEqual(count, 5)
        for n in range(count):
            cid, flags, off, size = struct.unpack_from("<4sIII", data, idx + 8 + 16 * n)
            self.assertEqual(cid, b"00dc")
            self.assertEqual(flags, 0x10)
            self.assertEqual(data[base + off:base + off + 4], b"00dc")
            self.assertEqual(struct.unpack_from("<I", data, base + off + 4)[0], size)
            self.assertEqual(size, len(frames[n]))

    def test_odd_frames_are_padded(self):
        frames = [fake_jpeg(64, 64, 33), fake_jpeg(64, 64, 34), fake_jpeg(64, 64, 35)]
        path, _ = self._write(frames, fps=2)
        self.assertEqual(avi_info(path)["frames"], 3)

    def test_integer_fps_uses_scale_one(self):
        path, _ = self._write([fake_jpeg(64, 64, 10)], fps=10)
        info = avi_info(path)
        self.assertEqual(info["fps"], 10.0)
        self.assertEqual(info["usec_per_frame"], 100000)

    def test_power_loss_after_refresh_is_playable(self):
        """No finalize(): only the periodic header refresh ran."""
        path = os.path.join(tempfile.mkdtemp(), "cut.avi")
        w = AviWriter(path, fps=5, refresh_s=0)
        w.start()
        for n in range(3):
            w.write_frame(fake_jpeg(80, 60, 20 + n))
        w._refresh()
        w.f.close()
        w.f = None
        info = avi_info(path)
        self.assertEqual(info["frames"], 3)
        self.assertEqual(info["header_frames"], 3)
        self.assertEqual(info["index"], 0, "no idx1 without finalize")
        self.assertEqual(info["riff_size"] + 8, info["file_size"])

    def test_finalize_twice_is_harmless(self):
        path, w = self._write([fake_jpeg(64, 64, 10)], fps=5)
        self.assertEqual(w.finalize(), 0)
        self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
