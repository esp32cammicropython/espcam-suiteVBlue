"""
VideoRecorder (AVI container, sidecar, free-space guard, stop reasons) and
the timelapse AVI writer, on the host with a fake camera behind a real
FrameHub. The app modules import esp32cam.wifi / esp32cam.led, which need the
``network`` and ``machine`` modules of the device; empty stand-ins are
installed first.

Run from the repo root:  python -m unittest tests.test_video_recorder -v
"""
import asyncio
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(_ROOT, "lib"), _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

# Device-only modules: provide empty stand-ins so the app imports on a host.
_STUBS = {
    "network": ("WLAN", "STA_IF", "AP_IF", "AUTH_WPA2_PSK", "AUTH_OPEN"),
    "machine": ("Pin", "PWM", "ADC", "Timer", "Signal", "reset", "soft_reset",
                "deepsleep", "lightsleep", "RTC", "SDCard"),
}
for _name, _attrs in _STUBS.items():
    if _name not in sys.modules:
        _mod = types.ModuleType(_name)
        for _a in _attrs:
            setattr(_mod, _a, object)
        sys.modules[_name] = _mod

from apps import video_app                      # noqa: E402
from apps.video_app import VideoRecorder        # noqa: E402
from apps.timelapse_app import TimelapseAvi    # noqa: E402
from esp32cam.avi import AviWriter, avi_info    # noqa: E402
from esp32cam.framehub import FrameHub          # noqa: E402
from esp32cam.log import ERROR, get_logger      # noqa: E402

get_logger("video_app").set_level(ERROR)   # keep the test output readable
get_logger("timelapse").set_level(ERROR)


class DictConfig:
    """Dot-notation .get() like esp32cam.config.Config, backed by a dict."""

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


class FakeCamera:
    """Tiny valid JPEGs (SOI + SOF0 + SOS + payload + EOI)."""

    def __init__(self):
        self.captures = 0

    async def capture(self):
        self.captures += 1
        return video_app_jpeg(64, 48, self.captures)


def video_app_jpeg(width, height, n):
    import struct
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    sos = b"\xff\xda" + struct.pack(">HB", 8, 1) + b"\x01\x00\x00\x3f\x00"
    payload = bytes((n + i) & 0x7F for i in range(40))
    return b"\xff\xd8" + sof + sos + payload + b"\xff\xd9"


class RecorderTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.hub = None

    def tearDown(self):
        if self.hub is not None:
            self.hub.stop()

    def _recorder(self, video_cfg=None, gallery_dir=None):
        self.hub = FrameHub(FakeCamera(), min_interval=0.01)
        cfg = DictConfig({"video": video_cfg or {}})
        return VideoRecorder(camera=None, gallery_dir=gallery_dir or self.dir,
                             config=cfg, frame_hub=self.hub)

    async def _wait_finished(self, rec, timeout=3.0):
        task = rec.task
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except asyncio.CancelledError:
                pass


class TestAviRecording(RecorderTestCase):
    async def test_avi_recording_with_sidecar(self):
        rec = self._recorder()
        res = await rec.start(fps=20, duration=5)
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual(res["container"], "avi")
        self.assertTrue(rec.filename.endswith(".avi"))
        await asyncio.sleep(0.4)
        res = await rec.stop()
        self.assertEqual(res["status"], "ok")
        st = rec.get_status()
        self.assertFalse(st["is_recording"])
        self.assertEqual(st["stopped_reason"], "user")
        self.assertGreaterEqual(st["frame_count"], 3)
        self.assertGreater(st["measured_fps"], 0)
        self.assertEqual(st["size"], "64x48")
        self.assertEqual(self.hub.subscriber_count(), 0, "recorder unsubscribed")

        path = os.path.join(self.dir, rec.filename)
        info = avi_info(path)
        self.assertTrue(info["riff_ok"])
        self.assertEqual(info["frames"], st["frame_count"])
        self.assertEqual(info["header_frames"], st["frame_count"])
        self.assertEqual((info["width"], info["height"]), (64, 48))
        self.assertAlmostEqual(info["fps"], st["measured_fps"], places=1)

        sidecar = os.path.join(self.dir, rec.filename[:-4] + ".txt")
        with open(sidecar, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("container: avi", text)
        self.assertIn("target_fps: 20", text)
        self.assertIn("stopped: user", text)
        self.assertIn("frames: %d" % st["frame_count"], text)
        self.assertIn("size: 64x48", text)
        self.assertIn("bytes: %d" % st["bytes"], text)
        self.assertRegex(text, r"start: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

    async def test_sidecar_can_be_disabled(self):
        rec = self._recorder({"sidecar": False})
        await rec.start(fps=20, duration=5)
        await asyncio.sleep(0.1)
        await rec.stop()
        self.assertEqual(os.listdir(self.dir), [rec.filename])

    async def test_mjpeg_container_writes_raw_frames(self):
        rec = self._recorder({"container": "mjpeg"})
        res = await rec.start(fps=20, duration=5)
        self.assertEqual(res["container"], "mjpeg")
        await asyncio.sleep(0.2)
        await rec.stop()
        path = os.path.join(self.dir, rec.filename)
        self.assertTrue(rec.filename.endswith(".mjpeg"))
        with open(path, "rb") as fh:
            data = fh.read()
        self.assertEqual(data.count(b"\xff\xd8\xff\xc0"), rec.frame_count)
        with open(os.path.join(self.dir, rec.filename[:-6] + ".txt"), encoding="utf-8") as fh:
            self.assertIn("container: mjpeg", fh.read())

    async def test_unknown_container_falls_back_to_avi(self):
        rec = self._recorder({"container": "mp4"})
        res = await rec.start(fps=20, duration=5)
        self.assertEqual(res["container"], "avi")
        await rec.stop()

    async def test_max_duration_stops_and_finalizes(self):
        rec = self._recorder()
        await rec.start(fps=20, duration=0.3)
        await self._wait_finished(rec)
        st = rec.get_status()
        self.assertFalse(st["is_recording"])
        self.assertEqual(st["stopped_reason"], "max_duration")
        self.assertGreaterEqual(st["frame_count"], 1)
        self.assertTrue(avi_info(os.path.join(self.dir, rec.filename))["riff_ok"])

    async def test_write_error_sets_error_reason_without_crashing(self):
        rec = self._recorder()
        await rec.start(fps=20, duration=5)
        with mock.patch.object(AviWriter, "write_frame", side_effect=OSError("disk gone")):
            await asyncio.sleep(0.2)
            await self._wait_finished(rec)
        st = rec.get_status()
        self.assertFalse(st["is_recording"])
        self.assertEqual(st["stopped_reason"], "error")
        self.assertEqual(st["frame_count"], 0)
        self.assertTrue(avi_info(os.path.join(self.dir, rec.filename))["riff_ok"])

    async def test_double_start_is_rejected(self):
        rec = self._recorder()
        self.assertEqual((await rec.start(fps=20, duration=5))["status"], "ok")
        self.assertEqual((await rec.start(fps=20, duration=5))["status"], "error")
        await rec.stop()
        self.assertEqual((await rec.stop())["status"], "error")


class TestSpaceGuard(RecorderTestCase):
    async def test_low_space_refuses_to_start(self):
        rec = self._recorder({"min_free_kb": 10 ** 9})
        res = await rec.start(fps=20, duration=5)
        self.assertEqual(res["status"], "error")
        self.assertIn("free space", res["message"])
        self.assertFalse(rec.is_recording)
        self.assertEqual(os.listdir(self.dir), [])

    async def test_low_space_during_recording_stops_gracefully(self):
        rec = self._recorder()
        await rec.start(fps=20, duration=5)      # space check passed here
        rec._free_kb = lambda path: 0             # ...but the card is "full" now
        saved = video_app.SPACE_CHECK_FRAMES
        video_app.SPACE_CHECK_FRAMES = 3
        try:
            await self._wait_finished(rec)
        finally:
            video_app.SPACE_CHECK_FRAMES = saved
        st = rec.get_status()
        self.assertFalse(st["is_recording"])
        self.assertEqual(st["stopped_reason"], "low_space")
        self.assertEqual(st["frame_count"], 3)
        info = avi_info(os.path.join(self.dir, rec.filename))
        self.assertTrue(info["riff_ok"])
        self.assertEqual(info["frames"], 3, "file finalized with every written frame")

    async def test_missing_gallery_dir_is_an_error_not_a_crash(self):
        rec = self._recorder(gallery_dir="/nonexistent-%d" % os.getpid())
        res = await rec.start(fps=20, duration=5)
        self.assertEqual(res["status"], "error")
        self.assertIn("not available", res["message"])
        self.assertFalse(rec.is_recording)


class TestTimelapseAvi(unittest.TestCase):
    def _frames(self, n):
        return [video_app_jpeg(160, 120, i) for i in range(n)]

    def test_frames_go_into_one_playable_avi_with_sidecar(self):
        d = tempfile.mkdtemp()
        cfg = DictConfig({"sd": {"gallery_dir": d},
                          "timelapse": {"playback_fps": 15, "interval_seconds": 60}})
        avi = TimelapseAvi(cfg)
        for fr in self._frames(4):
            self.assertTrue(avi.add(fr))
        avi.close("stopped")
        self.assertEqual(len(avi.files), 1)
        info = avi_info(os.path.join(d, avi.files[0]))
        self.assertTrue(info["riff_ok"])
        self.assertEqual(info["frames"], 4)
        self.assertEqual(info["fps"], 15.0, "playback rate, not capture rate")
        self.assertEqual((info["width"], info["height"]), (160, 120))
        sidecar = os.path.join(d, avi.files[0][:-4] + ".txt")
        with open(sidecar, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("playback_fps: 15", text)
        self.assertIn("frames: 4", text)
        self.assertIn("stopped: stopped", text)

    def test_rolls_over_at_max_size(self):
        d = tempfile.mkdtemp()
        cfg = DictConfig({"sd": {"gallery_dir": d}})
        avi = TimelapseAvi(cfg)
        import apps.timelapse_app as tl
        saved = tl.AVI_MAX_BYTES
        tl.AVI_MAX_BYTES = 200
        try:
            for fr in self._frames(6):
                avi.add(fr)
        finally:
            tl.AVI_MAX_BYTES = saved
        avi.close("stopped")
        self.assertGreaterEqual(len(avi.files), 2, "a new file per roll-over")
        for name in avi.files[:-1]:
            self.assertTrue(avi_info(os.path.join(d, name))["riff_ok"])
        self.assertEqual(avi.frames, 6)

    def test_low_space_skips_frames_without_creating_a_file(self):
        d = tempfile.mkdtemp()
        cfg = DictConfig({"sd": {"gallery_dir": d}, "video": {"min_free_kb": 10 ** 9}})
        avi = TimelapseAvi(cfg)
        self.assertFalse(avi.add(self._frames(1)[0]))
        avi.close("stopped")
        self.assertEqual(os.listdir(d), [])


class TestStatusShape(unittest.TestCase):
    def test_status_exposes_new_fields(self):
        rec = VideoRecorder(camera=None)
        st = rec.get_status()
        for key in ("is_recording", "filename", "fps", "container", "frame_count",
                    "measured_fps", "bytes", "size", "stopped_reason"):
            self.assertIn(key, st)
        self.assertEqual(st["container"], "avi")
        self.assertEqual(st["frame_count"], 0)
        self.assertIsNone(st["stopped_reason"])


if __name__ == "__main__":
    unittest.main()
