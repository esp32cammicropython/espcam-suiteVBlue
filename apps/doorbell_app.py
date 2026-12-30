"""
ESP32-CAM Smart Doorbell Application (reset-button / wake-pin trigger).

One wake -> connect -> still to SD -> short AVI clip -> log -> notify
(SD / webhook / MQTT) -> deep sleep. The PWDN hack of the old firmware is
gone: deinit() on the cnadler86 API releases the sensor cleanly before deep
sleep.

v2.0.1 -- a better doorbell, every new feature behind a config key with a
safe default (see CONFIGURATION.md, "Doorbell"):

- LED ring pattern on a press (``doorbell.led_ring``, default on), LED on
  while the camera works;
- besides the still, an MJPEG-in-AVI clip of ``doorbell.clip_seconds``
  (default 5, 0 = off) recorded through a FrameHub subscription into the
  gallery directory, so the gallery page can play it in the browser;
  ``doorbell.max_clip_seconds`` (30) is a hard guard;
- a cooldown (``doorbell.cooldown_s``, default 10) that survives deep sleep
  through the log file, so a held button cannot ring in a loop;
- every press is appended to ``<gallery_dir>/doorbell_log.txt`` (epoch, time,
  file names) and the file is trimmed to ``doorbell.log_lines`` (50) lines;
- ``doorbell.webhook_url`` (or the global webhook) gets the JSON event with
  the file names; ``doorbell.send_photo`` additionally POSTs the still as
  ``image/jpeg``;
- MQTT (when enabled) publishes the event on ``doorbell.mqtt_topic``
  (default ``esp32cam/doorbell``) plus the legacy ``<prefix>/event`` and
  the still as binary on ``<prefix>/image`` (Home Assistant camera).

The app is synchronous and about to deep sleep, so notifications run after
the media is safely on the card -- they never delay the capture -- and the
AVI is finalized (``AviWriter.finalize``) before any sleep happens.

Hardware objects are injected into :class:`Doorbell`, so the whole flow runs
on a host with fakes (tests/test_doorbell.py).

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import machine
import time
import gc
import os
import json

try:
    import asyncio
except ImportError:
    import uasyncio as asyncio

from esp32cam import get_logger
from esp32cam.board import Board
from esp32cam.camera import Camera
from esp32cam.led import LED
from esp32cam.wifi import WiFiManager
from esp32cam.utils import image_to_base64, send_webhook_json, send_webhook_bytes
from esp32cam.sd import SDManager
from esp32cam.mqtt import MQTTManager
from esp32cam.avi import AviWriter
from esp32cam.framehub import FrameHub

log = get_logger("doorbell")

try:
    _ticks_ms = time.ticks_ms            # MicroPython
    _ticks_diff = time.ticks_diff
except AttributeError:                   # CPython (host tests)
    _ticks_ms = lambda: int(time.monotonic() * 1000)
    _ticks_diff = lambda a, b: a - b

LOG_NAME = "doorbell_log.txt"
DEFAULT_LOG_LINES = 50
NO_FRAME_TIMEOUTS = 10       # consecutive 1 s waits without a frame -> stop


def _num(cfg, key, default, lo=None, hi=None):
    """cfg.get(key) as float, clamped; bad values fall back to default."""
    try:
        value = float(cfg.get(key, default))
    except (TypeError, ValueError):
        value = float(default)
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def _fmt_time(t):
    return "%04d-%02d-%02d %02d:%02d:%02d" % (t[0], t[1], t[2], t[3], t[4], t[5])


def _stamp(t):
    """File-name timestamp of a time tuple: YYYYMMDD-HHMMSS."""
    return "%04d%02d%02d-%02d%02d%02d" % (t[0], t[1], t[2], t[3], t[4], t[5])


# ----------------------------------------------------------------------------
# Bounded event log
# ----------------------------------------------------------------------------
def read_log(path, max_lines=DEFAULT_LOG_LINES):
    """The last ``max_lines`` non-empty lines of the log, [] when missing."""
    try:
        with open(path) as f:
            lines = [line.rstrip("\n") for line in f if line.strip()]
    except OSError:
        return []
    return lines[-max_lines:]


def append_log(path, line, max_lines=DEFAULT_LOG_LINES):
    """Append one event and keep only the last ``max_lines`` lines (the file
    is rewritten: at most ~50 short lines on a FAT card). Returns True on
    success; a failing log never stops the ring."""
    lines = read_log(path, max_lines)
    lines.append(line)
    lines = lines[-max_lines:]
    try:
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        return True
    except OSError as e:
        log.warning("Could not write %s: %s", path, e)
        return False


def last_ring_epoch(path):
    """Epoch of the newest log entry (first field), 0 when unknown."""
    lines = read_log(path, 1)
    if not lines:
        return 0
    try:
        return int(lines[0].split(" ", 1)[0])
    except (ValueError, IndexError):
        return 0


# ----------------------------------------------------------------------------
# Clip recording (FrameHub -> AviWriter)
# ----------------------------------------------------------------------------
class _CamAdapter:
    """AsyncCamera-like wrapper around the synchronous Camera so a FrameHub
    can drive it: the loop gets a yield before and after each capture."""

    def __init__(self, cam):
        self.cam = cam

    async def capture(self):
        await asyncio.sleep(0)
        jpeg = self.cam.capture()
        await asyncio.sleep(0)
        return jpeg


async def record_clip(hub, path, seconds, fps=5, max_frames=None,
                      writer_cls=AviWriter, frame_timeout=1.0):
    """Record up to ``seconds`` of hub frames into an AVI at ``path``.

    Returns ``{"file", "frames", "reason"}`` with reason ``done``,
    ``max_frames`` or ``no_frames``. The writer is finalized in
    ``finally`` -- before anything else happens -- so the file is complete
    even when the loop is cancelled or the camera stalls. ``writer_cls``
    is injectable for the host tests.
    """
    writer = writer_cls(path, fps=fps)
    sub = None
    frames = 0
    reason = "done"
    stalls = 0
    deadline = _ticks_ms() + int(seconds * 1000)
    try:
        writer.start()
        sub = hub.subscribe(1.0 / fps if fps > 0 else 0.2)
        while True:
            if _ticks_diff(_ticks_ms(), deadline) >= 0:
                break
            if max_frames is not None and frames >= max_frames:
                reason = "max_frames"
                break
            jpeg = await sub.get(frame_timeout)
            if not jpeg:
                stalls += 1
                if stalls >= NO_FRAME_TIMEOUTS:
                    reason = "no_frames"
                    break
                continue
            stalls = 0
            writer.write_frame(jpeg)
            frames += 1
            del jpeg
    finally:
        if sub is not None:
            hub.unsubscribe(sub)
        try:
            measured = writer.measured_fps() if hasattr(writer, "measured_fps") else None
            writer.finalize(fps=measured)
        except Exception as e:
            log.error("Clip finalize failed: %s", e)
            reason = "error"
    log.info("Clip %s: %d frames (%s)", path, frames, reason)
    return {"file": path, "frames": frames, "reason": reason}


# ----------------------------------------------------------------------------
# The doorbell
# ----------------------------------------------------------------------------
class Doorbell:
    """One press: LED ring -> still to SD -> AVI clip -> log -> notify.

    Every hardware object is injected; ``run()`` wires the real ones and
    the tests use fakes.
    """

    def __init__(self, cfg, camera=None, led=None, sd=None, connected=True,
                 notifier=None, clock=None, hub_factory=FrameHub,
                 writer_cls=AviWriter):
        self.cfg = cfg
        self.camera = camera              # sync Camera: capture()
        self.led = led
        self.sd = sd                      # SDManager (or None = no SD)
        self.connected = connected
        self.notifier = notifier          # callable(payload, jpeg, url) or None
        self.clock = clock or time.time
        self.hub_factory = hub_factory
        self.writer_cls = writer_cls
        self.gallery_dir = cfg.get("sd.gallery_dir", "/sd/captures")
        self.log_path = cfg.get("doorbell.log_file", None) or \
            self.gallery_dir + "/" + LOG_NAME
        self.log_lines = int(_num(cfg, "doorbell.log_lines",
                                  DEFAULT_LOG_LINES, 1, 500))
        self._last_ring = 0
        self._feedback_given = False

    # -- config helpers ----------------------------------------------------
    def cooldown_s(self):
        return _num(self.cfg, "doorbell.cooldown_s", 10, 0, None)

    def clip_fps(self):
        return int(_num(self.cfg, "doorbell.clip_fps", 5, 1, 15))

    def clip_seconds(self):
        """Configured clip length clamped to the max_clip_seconds guard."""
        clip = _num(self.cfg, "doorbell.clip_seconds", 5, 0, None)
        cap = _num(self.cfg, "doorbell.max_clip_seconds", 30, 1, None)
        return min(clip, cap)

    def webhook_url(self):
        """doorbell.webhook_url, else the global webhook when enabled."""
        url = self.cfg.get("doorbell.webhook_url")
        if url:
            return url
        if self.cfg.get("webhook.enabled"):
            return self.cfg.get("webhook.url")
        return None

    # -- cooldown ----------------------------------------------------------
    def in_cooldown(self):
        """True within cooldown_s of the last press. The last press is
        remembered in RAM (same boot) and in the log file (across deep
        sleep). A clock that went backwards (reboot without NTP) never
        blocks: a press then always rings."""
        cooldown = self.cooldown_s()
        if cooldown <= 0:
            return False
        now = self.clock()
        last = max(self._last_ring, last_ring_epoch(self.log_path))
        if now < last:
            return False
        return (now - last) < cooldown

    # -- LED ---------------------------------------------------------------
    def _led_ok(self):
        return bool(self.led) and self.led.is_available()

    def ring_feedback(self):
        """LED ring pattern for the press. Called as soon as the board wakes
        (immediate feedback) and again from ring(); the pattern runs once
        per boot."""
        if self._feedback_given or not self._led_ok():
            return
        if not self.cfg.get("doorbell.led_ring", True):
            return
        self._feedback_given = True
        try:
            self.led.blink(times=3, on_ms=120, off_ms=80)   # ring-ring-ring
        except Exception as e:
            log.debug("LED ring pattern failed: %s", e)

    def _ring_led(self):
        self.ring_feedback()
        if self._led_ok():
            try:
                self.led.on()                        # steady: working
            except Exception as e:
                log.debug("LED on failed: %s", e)

    def _done_led(self, ok):
        if not self._led_ok():
            return
        try:
            self.led.off()
            self.led.blink(times=2 if ok else 5, on_ms=100, off_ms=100)
        except Exception as e:
            log.debug("LED done pattern failed: %s", e)

    # -- media -------------------------------------------------------------
    def _save_still(self, jpeg, stamp):
        """doorbell_<stamp>.jpg in the gallery; returns the name or None."""
        if self.sd is None:
            return None
        try:
            if not self.sd.mount():
                return None
            name = "doorbell_%s.jpg" % stamp
            return self.sd.save_image(jpeg, prefix="doorbell", filename=name)
        except Exception as e:
            log.error("SD backup failed: %s", e)
            return None

    def _record_clip(self, stamp):
        """doorbell_<stamp>.avi via a FrameHub subscription, or None when
        clips are off, the card is missing or no frame arrived. The file is
        finalized before this returns."""
        seconds = self.clip_seconds()
        if seconds <= 0 or self.camera is None:
            return None
        if self.sd is None or not self.sd.mount():
            return None
        name = "doorbell_%s.avi" % stamp
        path = "%s/%s" % (self.gallery_dir, name)
        fps = self.clip_fps()
        max_frames = int(self.clip_seconds() * fps) + fps   # hard length guard
        hub = self.hub_factory(_CamAdapter(self.camera), min_interval=1.0 / fps)
        try:
            info = asyncio.run(record_clip(hub, path, seconds, fps, max_frames,
                                           self.writer_cls))
        except Exception as e:
            log.error("Clip recording failed: %s", e)
            info = {"frames": 0}
        finally:
            hub.stop()
        if info.get("frames", 0) <= 0 or info.get("reason") == "error":
            try:
                os.remove(path)                # no empty files in the gallery
            except OSError:
                pass
            return None
        return name

    # -- notifications (after the media is on the card; never before) ------
    def _notify(self, jpeg, still, clip, stamp, epoch):
        if not self.connected:
            return
        url = self.webhook_url()
        payload = {
            "device": "esp32cam-doorbell",
            "event": "doorbell_ring",
            "timestamp": epoch,
            "time": stamp,
            "file": still,
            "clip": clip,
        }
        if url:
            if self.notifier is not None:
                try:
                    self.notifier(payload, jpeg, url)
                except Exception as e:
                    log.error("Notifier failed: %s", e)
            else:
                self._send_webhook(url, payload, jpeg)
        if self.cfg.get("mqtt.enabled", False):
            self._publish_mqtt(payload, jpeg)

    def _send_webhook(self, url, payload, jpeg):
        """JSON event, then (doorbell.send_photo) the still as image/jpeg.
        With send_photo the JSON omits the base64 copy of the picture."""
        timeout = self.cfg.get("webhook.timeout", 10)
        send_photo = bool(self.cfg.get("doorbell.send_photo", False)) and jpeg
        if jpeg and not send_photo:
            b64 = image_to_base64(jpeg)           # as before: picture in JSON
            if b64:
                payload["image_base64"] = b64
            del b64
        send_webhook_json(url, payload, timeout=timeout)
        if send_photo:
            send_webhook_bytes(url, jpeg, "image/jpeg", timeout=timeout)

    def _publish_mqtt(self, payload, jpeg):
        """Event JSON on doorbell.mqtt_topic; legacy <prefix>/event JSON and
        the still as raw JPEG on <prefix>/image (MQTTManager.publish takes
        binary payloads; Home Assistant reads <prefix>/image)."""
        mqtt = None
        try:
            mqtt = MQTTManager(self.cfg)
            if not mqtt.connect():
                return
            topic = self.cfg.get("doorbell.mqtt_topic", "esp32cam/doorbell") \
                or "esp32cam/doorbell"
            body = json.dumps(payload).encode("utf-8")
            mqtt.publish(topic, body, "application/json")
            mqtt.publish_telemetry("event", {"event": payload["event"],
                                             "timestamp": payload["timestamp"],
                                             "file": payload["file"],
                                             "clip": payload["clip"]})
            if jpeg:
                mqtt.publish_image("image", jpeg)
        except Exception as e:
            log.error("MQTT failed: %s", e)
        finally:
            if mqtt:
                mqtt.disconnect()

    # -- the ring ----------------------------------------------------------
    def ring(self):
        """Handle one press. Returns a dict with ``status`` (``ok``,
        ``cooldown`` or ``capture_failed``) and the file names."""
        if self.in_cooldown():
            log.info("Pressed again within %ss: ignored (cooldown)",
                     self.cooldown_s())
            return {"status": "cooldown", "still": None, "clip": None}
        epoch = self.clock()
        t = time.localtime(epoch)
        stamp = _stamp(t)
        result = {"status": "ok", "still": None, "clip": None, "time": stamp}

        self._ring_led()
        jpeg = self.camera.capture() if self.camera is not None else None
        if not jpeg:
            # Not logged as a ring: a failed capture must not block the
            # next press (the error is on the serial console).
            log.error("Capture failed")
            result["status"] = "capture_failed"
            self._done_led(False)
            return result
        self._last_ring = epoch                # counts for the cooldown
        log.info("Captured %d bytes", len(jpeg))

        result["still"] = self._save_still(jpeg, stamp)
        result["clip"] = self._record_clip(stamp)     # finalized on return
        gc.collect()

        line = "%d %s %s %s" % (int(epoch), _fmt_time(t),
                                result["still"] or "-", result["clip"] or "-")
        append_log(self.log_path, line, self.log_lines)
        log.info("Doorbell event: %s", line)

        self._notify(jpeg, result["still"], result["clip"], stamp, epoch)
        del jpeg
        self._done_led(True)
        return result


# ----------------------------------------------------------------------------
# App entry point
# ----------------------------------------------------------------------------
def _sleep_until_next_ring(cfg):
    wake_gpio = cfg.get("doorbell.wake_gpio", None)
    if wake_gpio is not None:
        try:
            import esp32
            pin = machine.Pin(int(wake_gpio), machine.Pin.IN, machine.Pin.PULL_UP)
            start = time.ticks_ms()
            while pin.value() == 0:
                if time.ticks_diff(time.ticks_ms(), start) > 10000:
                    break
                time.sleep_ms(50)
            time.sleep_ms(200)
            esp32.wake_on_ext0(pin=pin, level=esp32.WAKEUP_ALL_LOW)
            log.info("Wake pin GPIO%d armed", wake_gpio)
        except Exception as e:
            log.error("Wake pin config failed (%s); sleeping until RST", e)
    else:
        log.info("Sleeping. Press RST (or EN button) to ring again.")

    machine.deepsleep()


def run(cfg):
    log.info("=== Smart Doorbell Ring ===")

    board = Board(cfg.get("board.variant", "ai_thinker"))
    led = LED(board, cfg=cfg)

    log.info("Connecting to WiFi...")
    wifi = WiFiManager()
    connected = False
    ssid = cfg.get("wifi.sta.ssid")
    password = cfg.get("wifi.sta.password")
    if ssid and password:
        gc.collect()
        connected = wifi.start_sta(ssid, password, hostname="doorbell",
                                   timeout=10,
                                   reconnect=cfg.get("wifi.sta.reconnect", True),
                                   sync_ntp=cfg.get("ntp.enabled", True),
                                   ntp_offset=cfg.get("ntp.timezone_offset", 0))
    else:
        log.warning("No WiFi credentials configured")

    # SD first: the cooldown lives in the log file on the card.
    sd = None
    if cfg.get("sd.enabled", True):
        try:
            sd = SDManager(cfg=cfg)
            sd.mount()
        except Exception as e:
            log.error("SD init failed: %s", e)
            sd = None

    doorbell = Doorbell(cfg, camera=None, led=led, sd=sd, connected=connected)
    doorbell.ring_feedback()                 # immediate: the press was seen
    if doorbell.in_cooldown():
        # Checked after WiFi/NTP so time.time() is meaningful.
        log.info("Last ring was less than %ss ago; not ringing again",
                 doorbell.cooldown_s())
        led.off()
        wifi.stop()
        if sd:
            try:
                sd.unmount()
            except Exception:
                pass
        _sleep_until_next_ring(cfg)
        return

    log.info("Initializing camera...")
    cam = Camera(board)
    try:
        gc.collect()
        cam.init(frame_size=cfg.get("camera.frame_size", "VGA"),
                 quality=cfg.get("camera.quality", 85),
                 quality_legacy=cfg.get("camera.quality_legacy"))
        cam.apply_image_settings(cfg)
    except Exception as e:
        log.error("Camera init failed: %s", e)
        cam.deinit()
        _sleep_until_next_ring(cfg)
        return

    doorbell.camera = cam
    try:
        result = doorbell.ring()
    except Exception as e:
        log.error("Ring handling failed: %s", e)
        result = {"status": "error"}
    # The clip is finalized inside ring(); the sensor is released only now.
    cam.deinit()

    log.info("Going back to deep sleep...")
    wifi.stop()
    led.off()
    if sd:
        try:
            sd.unmount()
        except Exception:
            pass

    gc.collect()
    _sleep_until_next_ring(cfg)


if __name__ == "__main__":
    from esp32cam import Config
    try:
        _cfg = Config()
        _cfg.load()
        run(_cfg)
    except Exception as e:
        log.critical("Unhandled error: %s", e)
        try:
            machine.deepsleep(5000)
        except Exception:
            time.sleep(5)
