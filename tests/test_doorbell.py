"""Doorbell mode on the host with mocked hardware: cooldown, AVI clip via a
FrameHub subscription (finalize is called), bounded log file, webhook body.

The app modules import esp32cam.wifi / esp32cam.led, which need the
``network`` and ``machine`` modules of the device; empty stand-ins are
installed first. The real AviWriter and FrameHub are used with a fake sync
camera; the real SDManager writes into a temp dir with the mount patched.

Run from the repo root:  python -m unittest tests.test_doorbell -v
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(_ROOT, "lib"), _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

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

from apps import doorbell_app                      # noqa: E402
from apps.doorbell_app import (Doorbell, record_clip, append_log,  # noqa: E402
                               read_log, last_ring_epoch)
from esp32cam.avi import AviWriter, avi_info        # noqa: E402
from esp32cam.framehub import FrameHub              # noqa: E402
from esp32cam.log import ERROR, get_logger          # noqa: E402
from esp32cam.sd import SDManager                   # noqa: E402
import esp32cam.sd as sd_module                     # noqa: E402

get_logger("doorbell").set_level(ERROR)
get_logger("sd").set_level(ERROR)
get_logger("framehub").set_level(ERROR)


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


_DEFAULT = object()


class Clock:
    def __init__(self, now=1767094800.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeCamera:
    """Sync camera: valid tiny JPEGs, or None to simulate a failed capture."""

    def __init__(self, fail=False):
        self.captures = 0
        self.fail = fail
        self.events = None

    def capture(self):
        self.captures += 1
        if self.fail:
            return None
        if self.events is not None:
            self.events.append("capture")
        return jpeg(self.captures)


def jpeg(n):
    return b"\xff\xd8\xff\xc0" + b"\x10\x00" + bytes((n + i) & 0x7F for i in range(30)) + b"\xff\xd9"


class FakeLED:
    def __init__(self, events=None, available=True):
        self.calls = []
        self.events = events
        self.available = available
        self.state = False

    def is_available(self):
        return self.available

    def on(self):
        self.calls.append("on")
        self.state = True
        if self.events is not None:
            self.events.append("led-on")

    def off(self):
        self.calls.append("off")
        self.state = False
        if self.events is not None:
            self.events.append("led-off")

    def blink(self, times=3, on_ms=100, off_ms=100):
        self.calls.append(("blink", times))
        if self.events is not None:
            self.events.append("led-blink%d" % times)


class FakeAviWriter:
    """AviWriter stand-in that only records what the recorder does to it."""

    instances = []

    def __init__(self, path, fps=5.0, width=None, height=None, refresh_s=5.0):
        self.path = path
        self.fps = fps
        self.frames = 0
        self.started = False
        self.finalize_calls = 0
        self.closed = False
        self.fps_at_finalize = None
        FakeAviWriter.instances.append(self)

    def start(self):
        self.started = True
        return self

    def write_frame(self, jpeg_bytes):
        self.frames += 1
        return self.frames

    def measured_fps(self):
        return 4.5

    def finalize(self, fps=None):
        self.finalize_calls += 1
        self.fps_at_finalize = fps
        self.closed = True
        return self.frames


class Notifier:
    def __init__(self, events=None):
        self.calls = []
        self.events = events

    def __call__(self, payload, jpeg_bytes, url):
        self.calls.append((payload, jpeg_bytes, url))
        if self.events is not None:
            self.events.append("notify")


class DoorbellTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        FakeAviWriter.instances = []
        self.cfg = DictConfig({
            "sd": {"gallery_dir": self.dir},
            "doorbell": {"clip_seconds": 0.12, "cooldown_s": 10, "clip_fps": 20},
            "webhook": {"enabled": False},
        })
        self.clock = Clock()
        self.cam = FakeCamera()
        self.led = FakeLED()
        self.notifier = Notifier()
        patcher = mock.patch.object(sd_module, "_ensure_mounted", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        sd_module._is_mounted = True
        self.addCleanup(setattr, sd_module, "_is_mounted", False)
        self.sd = SDManager(mount_point="/sd", gallery_dir=self.dir)

    def _doorbell(self, camera=_DEFAULT, **kw):
        """A Doorbell wired to the fakes; camera=None really means no camera."""
        params = dict(camera=self.cam if camera is _DEFAULT else camera, led=self.led,
                      sd=self.sd, connected=True, notifier=self.notifier,
                      clock=self.clock)
        params.update(kw)
        return Doorbell(self.cfg, **params)


class TestCooldown(DoorbellTestCase):
    def test_second_press_within_cooldown_is_rejected(self):
        self.cfg.data["doorbell"]["webhook_url"] = "http://hub.local/ring"
        doorbell = self._doorbell()
        first = doorbell.ring()
        self.assertEqual(first["status"], "ok", first)
        captures = self.cam.captures
        self.clock.now += 2
        second = doorbell.ring()
        self.assertEqual(second["status"], "cooldown")
        self.assertEqual(self.cam.captures, captures, "no capture for a rejected press")
        self.assertEqual(len(self.notifier.calls), 1, "no notification either")
        self.assertFalse(self.led.state, "LED left off")

    def test_press_after_cooldown_rings_again(self):
        doorbell = self._doorbell()
        doorbell.ring()
        self.clock.now += 11
        self.assertEqual(doorbell.ring()["status"], "ok")

    def test_cooldown_zero_disables(self):
        self.cfg.data["doorbell"]["cooldown_s"] = 0
        doorbell = self._doorbell()
        doorbell.ring()
        self.assertFalse(doorbell.in_cooldown())

    def test_cooldown_survives_a_reboot_through_the_log_file(self):
        doorbell = self._doorbell()
        doorbell.ring()
        log_path = doorbell.log_path
        # deep sleep: a fresh instance, no RAM state, 4 s later
        self.clock.now += 4
        rebooted = self._doorbell()
        self.assertTrue(rebooted.in_cooldown())
        self.assertEqual(rebooted.ring()["status"], "cooldown")
        # 12 s after the first press: rings again
        self.clock.now += 8
        self.assertEqual(rebooted.ring()["status"], "ok")
        self.assertEqual(len(read_log(log_path)), 2)

    def test_clock_that_went_backwards_never_blocks(self):
        doorbell = self._doorbell()
        with open(doorbell.log_path, "w") as fh:         # RTC unsynced after reboot
            fh.write("1767094800 2025-12-30 12:00:00 doorbell_x.jpg doorbell_x.avi\n")
        self.clock.now = 946684800                       # year 2000
        self.assertFalse(doorbell.in_cooldown())

    def test_failed_capture_is_not_logged_and_does_not_block(self):
        doorbell = self._doorbell(camera=FakeCamera(fail=True))
        result = doorbell.ring()
        self.assertEqual(result["status"], "capture_failed")
        self.assertFalse(os.path.exists(doorbell.log_path))
        self.assertFalse(doorbell.in_cooldown())


class TestClip(DoorbellTestCase):
    def test_clip_is_recorded_via_framehub_and_finalized(self):
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        result = doorbell.ring()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["still"], "doorbell_%s.jpg" % result["time"])
        self.assertEqual(result["clip"], "doorbell_%s.avi" % result["time"])
        self.assertEqual(len(FakeAviWriter.instances), 1)
        writer = FakeAviWriter.instances[0]
        self.assertTrue(writer.started)
        self.assertGreaterEqual(writer.frames, 1)
        self.assertEqual(writer.finalize_calls, 1, "finalize() must run before sleeping")
        self.assertEqual(writer.fps_at_finalize, 4.5, "measured fps stored in the header")
        self.assertEqual(os.path.join(self.dir, "doorbell_%s.avi" % result["time"]), writer.path)
        # the real still was written next to it with the same stamp
        with open(os.path.join(self.dir, result["still"]), "rb") as fh:
            self.assertTrue(fh.read().startswith(b"\xff\xd8"))

    def test_real_avi_writer_clip_plays(self):
        doorbell = self._doorbell()
        result = doorbell.ring()
        path = os.path.join(self.dir, result["clip"])
        info = avi_info(path)
        self.assertTrue(info["riff_ok"])
        self.assertGreaterEqual(info["frames"], 1)
        self.assertGreater(info["width"], 0, "frame size read from the JPEG header")
        self.assertEqual(sorted(os.listdir(self.dir)), sorted([result["still"], result["clip"], "doorbell_log.txt"]))

    def test_finalize_runs_even_when_a_write_fails(self):
        class ExplodingWriter(FakeAviWriter):
            def write_frame(self, jpeg_bytes):
                raise OSError("disk gone")

        doorbell = self._doorbell(writer_cls=ExplodingWriter)
        result = doorbell.ring()
        self.assertIsNone(result["clip"])
        self.assertEqual(ExplodingWriter.instances[0].finalize_calls, 1)
        self.assertEqual(sorted(os.listdir(self.dir)),
                         [result["still"], "doorbell_log.txt"], "empty clip removed")

    def test_record_clip_stops_at_max_frames(self):
        hub = FrameHub(_SyncCamAdapter(self.cam), min_interval=0.005)
        try:
            info = asyncio.run(record_clip(hub, os.path.join(self.dir, "g.avi"),
                                           seconds=30, fps=20, max_frames=3,
                                           writer_cls=FakeAviWriter))
        finally:
            hub.stop()
        self.assertEqual(info["reason"], "max_frames")
        self.assertEqual(info["frames"], 3)
        self.assertEqual(hub.subscriber_count(), 0, "unsubscribed")
        self.assertEqual(FakeAviWriter.instances[-1].finalize_calls, 1)

    def test_record_clip_without_frames_finalizes_and_reports(self):
        class Dead:
            async def capture(self):
                return None

        hub = FrameHub(Dead(), min_interval=0.005)
        try:
            with mock.patch.object(doorbell_app, "NO_FRAME_TIMEOUTS", 2):
                info = asyncio.run(record_clip(hub, os.path.join(self.dir, "d.avi"),
                                               seconds=30, fps=20, writer_cls=FakeAviWriter,
                                               frame_timeout=0.02))
        finally:
            hub.stop()
        self.assertEqual(info["reason"], "no_frames")
        self.assertEqual(info["frames"], 0)
        self.assertEqual(FakeAviWriter.instances[-1].finalize_calls, 1)

    def test_max_clip_seconds_guards_the_configured_length(self):
        self.cfg.data["doorbell"]["clip_seconds"] = 999
        self.assertEqual(self._doorbell().clip_seconds(), 30)
        self.cfg.data["doorbell"]["max_clip_seconds"] = 7
        self.assertEqual(self._doorbell().clip_seconds(), 7)
        self.cfg.data["doorbell"]["clip_seconds"] = "garbage"
        self.assertEqual(self._doorbell().clip_seconds(), 5, "bad value -> default 5")

    def test_clip_disabled_with_zero_seconds(self):
        self.cfg.data["doorbell"]["clip_seconds"] = 0
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        result = doorbell.ring()
        self.assertEqual(result["status"], "ok")
        self.assertIsNone(result["clip"])
        self.assertEqual(FakeAviWriter.instances, [])
        self.assertEqual(sorted(os.listdir(self.dir)), sorted([result["still"], "doorbell_log.txt"]))

    def test_clip_is_skipped_without_sd(self):
        doorbell = self._doorbell(sd=None, writer_cls=FakeAviWriter)
        result = doorbell.ring()
        self.assertIsNone(result["still"])
        self.assertIsNone(result["clip"])
        self.assertEqual(FakeAviWriter.instances, [])

    def test_no_camera_means_no_clip_and_capture_failed(self):
        doorbell = self._doorbell(camera=None)
        self.assertEqual(doorbell.ring()["status"], "capture_failed")


class _SyncCamAdapter:
    """Gives FrameHub the async capture it expects over the fake sync camera."""

    def __init__(self, cam):
        self.cam = cam

    async def capture(self):
        await asyncio.sleep(0.005)
        return self.cam.capture()


class TestLog(DoorbellTestCase):
    def test_rotation_keeps_the_last_50_lines(self):
        path = os.path.join(self.dir, "doorbell_log.txt")
        with open(path, "w") as fh:
            for i in range(55):
                fh.write("%d 2025-12-30 12:%02d:00 s%d.jpg c%d.avi\n" % (1767094800 + i, i % 60, i, i))
        self.assertTrue(append_log(path, "1767095000 2025-12-30 12:30:00 new.jpg new.avi"))
        lines = read_log(path, 500)
        self.assertEqual(len(lines), 50)
        self.assertTrue(lines[-1].endswith("new.jpg new.avi"))
        self.assertEqual(lines[0].split()[3], "s6.jpg", "oldest entries dropped")
        self.assertEqual(last_ring_epoch(path), 1767095000)

    def test_ring_appends_timestamp_and_file_names(self):
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        result = doorbell.ring()
        lines = read_log(doorbell.log_path)
        self.assertEqual(len(lines), 1)
        epoch, _date, _clock, still, clip = lines[0].split()
        self.assertEqual(int(epoch), int(self.clock.now))
        self.assertEqual(" ".join(lines[0].split()[1:3]),
                         time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock.now)))
        self.assertEqual(still, result["still"])
        self.assertEqual(clip, result["clip"])

    def test_log_lines_setting_is_honoured(self):
        self.cfg.data["doorbell"]["log_lines"] = 5
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        self.assertEqual(doorbell.log_lines, 5)
        for _ in range(7):
            self.clock.now += 60
            doorbell.ring()
        self.assertEqual(len(read_log(doorbell.log_path)), 5)

    def test_missing_log_reads_as_empty(self):
        self.assertEqual(read_log(os.path.join(self.dir, "nope.txt")), [])
        self.assertEqual(last_ring_epoch(os.path.join(self.dir, "nope.txt")), 0)
        self.assertEqual(last_ring_epoch("garbage"), 0)


class TestNotifications(DoorbellTestCase):
    def test_webhook_body_contains_the_file_names(self):
        self.cfg.data["doorbell"]["webhook_url"] = "http://hub.local/ring"
        self.cfg.data["doorbell"]["send_photo"] = True
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        result = doorbell.ring()
        self.assertEqual(len(self.notifier.calls), 1)
        payload, photo, url = self.notifier.calls[0]
        self.assertEqual(url, "http://hub.local/ring")
        self.assertEqual(payload["event"], "doorbell_ring")
        self.assertEqual(payload["file"], result["still"])
        self.assertEqual(payload["clip"], result["clip"])
        self.assertEqual(payload["timestamp"], self.clock.now)
        self.assertTrue(photo.startswith(b"\xff\xd8"))

    def test_global_webhook_is_used_when_enabled(self):
        self.cfg.data["webhook"] = {"enabled": True, "url": "http://hub.local/global", "timeout": 3}
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        doorbell.ring()
        self.assertEqual(self.notifier.calls[0][2], "http://hub.local/global")
        self.cfg.data["doorbell"]["webhook_url"] = "http://hub.local/specific"
        self.assertEqual(self._doorbell().webhook_url(), "http://hub.local/specific",
                         "doorbell.webhook_url wins over the global webhook")

    def test_no_webhook_configured_sends_nothing(self):
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        doorbell.ring()
        self.assertEqual(self.notifier.calls, [])

    def test_offline_sends_nothing(self):
        self.cfg.data["doorbell"]["webhook_url"] = "http://hub.local/ring"
        doorbell = self._doorbell(connected=False, writer_cls=FakeAviWriter)
        doorbell.ring()
        self.assertEqual(self.notifier.calls, [])

    def test_real_senders_json_then_photo(self):
        self.cfg.data["doorbell"]["webhook_url"] = "http://hub.local/ring"
        self.cfg.data["doorbell"]["send_photo"] = True
        doorbell = self._doorbell(notifier=None, writer_cls=FakeAviWriter)
        sent = []
        with mock.patch.object(doorbell_app, "send_webhook_json",
                               side_effect=lambda url, payload, timeout: sent.append(("json", url, payload)) or True), \
                mock.patch.object(doorbell_app, "send_webhook_bytes",
                                  side_effect=lambda url, data, ctype, timeout: sent.append(("bytes", url, data, ctype)) or True):
            result = doorbell.ring()
        self.assertEqual([s[0] for s in sent], ["json", "bytes"])
        self.assertEqual(sent[0][2]["file"], result["still"])
        self.assertNotIn("image_base64", sent[0][2], "photo goes as a separate POST")
        self.assertEqual(sent[1][3], "image/jpeg")
        self.assertTrue(sent[1][2].startswith(b"\xff\xd8"))

    def test_legacy_json_webhook_keeps_the_base64_picture(self):
        self.cfg.data["webhook"] = {"enabled": True, "url": "http://hub.local/global"}
        doorbell = self._doorbell(notifier=None, writer_cls=FakeAviWriter)
        with mock.patch.object(doorbell_app, "send_webhook_json", return_value=True) as js, \
                mock.patch.object(doorbell_app, "send_webhook_bytes") as raw, \
                mock.patch.object(doorbell_app, "image_to_base64", return_value="QUJD") as b64:
            doorbell.ring()
        self.assertEqual(js.call_count, 1)
        self.assertEqual(raw.call_count, 0)
        self.assertEqual(js.call_args[0][1]["image_base64"], "QUJD")
        self.assertTrue(b64.called)

    def test_mqtt_publishes_doorbell_topic_event_and_image(self):
        self.cfg.data["mqtt"] = {"enabled": True, "broker": "mqtt.local", "topic_prefix": "home/cam"}
        published = []

        class FakeMQTT:
            def __init__(self, cfg):
                self.prefix = cfg.get("mqtt.topic_prefix")

            def connect(self):
                published.append(("connect",))
                return True

            def publish(self, topic, payload, content_type=None, retain=False):
                published.append((topic, payload, content_type))
                return True

            def publish_telemetry(self, suffix, data):
                return self.publish("%s/%s" % (self.prefix, suffix),
                                    json.dumps(data).encode("utf-8"), "application/json")

            def publish_image(self, suffix, jpeg_bytes, retain=False):
                return self.publish("%s/%s" % (self.prefix, suffix), jpeg_bytes, "image/jpeg")

            def disconnect(self):
                published.append(("disconnect",))

        doorbell = self._doorbell(notifier=None, writer_cls=FakeAviWriter)
        with mock.patch.object(doorbell_app, "MQTTManager", FakeMQTT):
            result = doorbell.ring()
        topics = [p[0] for p in published]
        self.assertEqual(topics, ["connect", "esp32cam/doorbell", "home/cam/event", "home/cam/image", "disconnect"])
        event = json.loads(published[1][1].decode("utf-8"))
        self.assertEqual(event["file"], result["still"])
        self.assertEqual(event["clip"], result["clip"])
        self.assertEqual(published[3][2], "image/jpeg")
        self.assertTrue(published[3][1].startswith(b"\xff\xd8"))

    def test_mqtt_topic_is_configurable(self):
        self.cfg.data["mqtt"] = {"enabled": True, "broker": "mqtt.local"}
        self.cfg.data["doorbell"]["mqtt_topic"] = "bell/front/door"
        published = []

        class FakeMQTT:
            def __init__(self, cfg):
                self.prefix = "esp32cam"

            def connect(self):
                return True

            def publish(self, topic, payload, content_type=None, retain=False):
                published.append(topic)
                return True

            def publish_telemetry(self, suffix, data):
                return True

            def publish_image(self, suffix, jpeg_bytes, retain=False):
                return True

            def disconnect(self):
                pass

        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        with mock.patch.object(doorbell_app, "MQTTManager", FakeMQTT):
            doorbell.ring()
        self.assertEqual(published, ["bell/front/door"])

    def test_mqtt_failure_does_not_break_the_ring(self):
        self.cfg.data["mqtt"] = {"enabled": True, "broker": "mqtt.local"}
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        with mock.patch.object(doorbell_app, "MQTTManager", side_effect=RuntimeError("no socket")):
            self.assertEqual(doorbell.ring()["status"], "ok")


class TestLedAndOrder(DoorbellTestCase):
    def test_led_ring_pattern_then_on_then_off_with_done_blink(self):
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        doorbell.ring()
        self.assertEqual(self.led.calls[0], ("blink", 3), "ring pattern")
        self.assertIn("on", self.led.calls)
        self.assertEqual(self.led.calls[-2:], ["off", ("blink", 2)])
        self.assertFalse(self.led.state)
        # the pattern is given once per boot, not again on the next ring
        self.clock.now += 60
        doorbell.ring()
        self.assertEqual(self.led.calls.count(("blink", 3)), 1)

    def test_led_ring_can_be_disabled(self):
        self.cfg.data["doorbell"]["led_ring"] = False
        doorbell = self._doorbell(writer_cls=FakeAviWriter)
        doorbell.ring()
        self.assertNotIn(("blink", 3), self.led.calls)

    def test_no_led_is_fine(self):
        doorbell = self._doorbell(led=None, writer_cls=FakeAviWriter)
        self.assertEqual(doorbell.ring()["status"], "ok")

    def test_order_capture_still_clip_log_notify(self):
        events = []
        self.cam.events = events
        self.led.events = events
        self.notifier.events = events
        self.cfg.data["doorbell"]["webhook_url"] = "http://hub.local/ring"
        doorbell = self._doorbell()                 # real AviWriter: a real file
        result = doorbell.ring()
        self.assertEqual(events[0], "led-blink3")
        self.assertEqual(events[1], "led-on")
        self.assertEqual(events[2], "capture")              # the still
        self.assertLess(events.index("capture"), events.index("notify"))
        # the clip frames were captured after the still and before the log line
        self.assertTrue(os.path.exists(os.path.join(self.dir, result["clip"])))
        self.assertTrue(os.path.exists(doorbell.log_path))
        self.assertEqual(events[-2], "led-off")


if __name__ == "__main__":
    unittest.main()
