"""
ESP32-CAM Timelapse / Intervalometer Application.

Captures a JPEG every timelapse.interval_seconds and dispatches it to the
SD card, a webhook and MQTT (with Home Assistant camera discovery).

``timelapse.format`` selects what lands on the SD card: ``jpg`` (default) saves
one JPEG per frame; ``avi`` appends every frame of the run to a single
MJPEG-in-AVI file (``lib/esp32cam/avi.py``) whose header carries
``timelapse.playback_fps``, so a 300 s interval plays back as smooth motion.

Note: this is a synchronous headless app by design (no web UI needed
between frames); FILE_STRUCTURE.md documents it as such.
"""

import machine
import os
import time
import gc
from esp32cam import get_logger
from esp32cam.avi import AviWriter
from esp32cam.board import Board
from esp32cam.camera import Camera
from esp32cam.led import LED
from esp32cam.wifi import WiFiManager
from esp32cam.utils import image_to_base64, send_webhook_json
from esp32cam.sd import SDManager
from esp32cam.mqtt import MQTTManager

try:
    from esp32cam.ha_discovery import HADiscovery
    HA_AVAILABLE = True
except ImportError:
    HA_AVAILABLE = False

log = get_logger("timelapse")

DEFAULT_INTERVAL = 300
AVI_MAX_BYTES = 1900 * 1024 * 1024   # roll over before the 32-bit AVI / FAT32 file limits
SPACE_CHECK_FRAMES = 25


def _timestamp():
    """Manual timestamp (MicroPython has no time.strftime)."""
    t = time.localtime()
    return "%04d%02d%02d-%02d%02d%02d" % (t[0], t[1], t[2], t[3], t[4], t[5])


class TimelapseAvi:
    """Appends timelapse frames to one AVI file (rolled over at ~1.9 GB).

    The header is re-patched every few seconds, so a power loss still leaves
    a playable file; ``close()`` writes the final index.  SD space is checked
    like the video recorder: when the card is nearly full the current file
    is finalized and frames are skipped until space is available again.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.gallery_dir = cfg.get("sd.gallery_dir", "/sd/captures")
        try:
            self.playback_fps = max(1, int(cfg.get("timelapse.playback_fps", 15) or 15))
        except (TypeError, ValueError):
            self.playback_fps = 15
        try:
            self.min_free_kb = int(cfg.get("video.min_free_kb", 5120) or 0)
        except (TypeError, ValueError):
            self.min_free_kb = 5120
        self.sidecar = bool(cfg.get("video.sidecar", True))
        self.writer = None
        self.files = []
        self.frames = 0
        self.stopped_reason = None
        self._low_space_logged = False

    def _free_kb(self):
        try:
            st = os.statvfs(self.gallery_dir)
            return (st[1] * st[4]) // 1024
        except OSError:
            return -1

    def _open(self):
        try:
            os.mkdir(self.gallery_dir)
        except OSError:
            pass
        name = "timelapse_%s.avi" % _timestamp()
        self.writer = AviWriter(self.gallery_dir + "/" + name, fps=self.playback_fps,
                                refresh_s=5)
        self.writer.start()
        self.writer.started = time.localtime()
        self.files.append(name)
        log.info("Timelapse AVI started: %s (playback %d fps)", name, self.playback_fps)

    def add(self, jpeg):
        """Append one frame. Returns True when the frame was written."""
        if self.writer is None:
            free_kb = self._free_kb()
            if free_kb >= 0 and self.min_free_kb > 0 and free_kb < self.min_free_kb:
                if not self._low_space_logged:
                    log.warning("SD card low on space (%d KB free); timelapse frames skipped",
                                free_kb)
                    self._low_space_logged = True
                return False
            self._low_space_logged = False
            self._open()
        self.writer.write_frame(jpeg)
        self.frames += 1
        if self.frames % SPACE_CHECK_FRAMES == 0:
            free_kb = self._free_kb()
            if free_kb >= 0 and self.min_free_kb > 0 and free_kb < self.min_free_kb:
                log.warning("SD card low on space (%d KB free); closing timelapse AVI",
                            free_kb)
                self.close("low_space")
                return True
        if self.writer is not None and self.writer.total_bytes >= AVI_MAX_BYTES:
            self.close("max_size")
        return True

    def close(self, reason="done"):
        """Finalize the current file (synchronous; safe on shutdown)."""
        writer = self.writer
        if writer is None:
            return
        self.writer = None
        self.stopped_reason = reason
        try:
            writer.finalize(fps=self.playback_fps)
            log.info("Timelapse AVI closed: %s (%d frames, %s)",
                     self.files[-1] if self.files else "?", writer.frame_count, reason)
            if self.sidecar:
                self._write_sidecar(writer)
        except Exception as e:
            log.error("Failed to finalize timelapse AVI: %s", e)

    def _write_sidecar(self, writer):
        if not self.files:
            return
        path = self.gallery_dir + "/" + self.files[-1].rsplit(".", 1)[0] + ".txt"
        t = getattr(writer, "started", None) or time.localtime()
        lines = (
            "start: %04d-%02d-%02d %02d:%02d:%02d" % (t[0], t[1], t[2], t[3], t[4], t[5]),
            "container: avi",
            "playback_fps: %d" % self.playback_fps,
            "interval_seconds: %s" % self.cfg.get("timelapse.interval_seconds", DEFAULT_INTERVAL),
            "frames: %d" % writer.frame_count,
            "bytes: %d" % writer.total_bytes,
            "size: %dx%d" % (writer.width, writer.height),
            "stopped: %s" % self.stopped_reason,
        )
        try:
            with open(path, "w") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError as e:
            log.warning("Could not write sidecar %s: %s", path, e)


def run(cfg):
    log.info("=== Timelapse App Starting ===")

    board = Board(cfg.get("board.variant", "ai_thinker"))
    led = LED(board, cfg=cfg)

    log.info("Connecting to WiFi...")
    wifi = WiFiManager()
    connected = False
    ssid = cfg.get("wifi.sta.ssid")
    password = cfg.get("wifi.sta.password")
    if ssid and password:
        gc.collect()
        connected = wifi.start_sta(ssid, password, hostname="timelapse-cam",
                                   timeout=15,
                                   reconnect=cfg.get("wifi.sta.reconnect", True),
                                   sync_ntp=cfg.get("ntp.enabled", True),
                                   ntp_offset=cfg.get("ntp.timezone_offset", 0))
    else:
        log.warning("No WiFi credentials configured; frames will only be "
                    "saved to the SD card")

    mqtt = None
    if connected and cfg.get("mqtt.enabled", False):
        try:
            mqtt = MQTTManager(cfg)
            if mqtt.connect():
                if HA_AVAILABLE:
                    ha = HADiscovery(mqtt, cfg)
                    ha.publish_camera_discovery()
                else:
                    log.info("HA Discovery skipped (module not installed)")
        except Exception as e:
            log.error("MQTT setup failed: %s", e)

    log.info("Initializing camera for timelapse...")
    cam = Camera(board)
    try:
        gc.collect()
        cam.init(frame_size=cfg.get("camera.frame_size", "SVGA"),
                 quality=cfg.get("camera.quality", 85),
                 quality_legacy=cfg.get("camera.quality_legacy"))
        cam.apply_image_settings(cfg)
    except Exception as e:
        log.error("Camera init failed: %s", e)
        if led.is_available():
            while True:
                led.flash(100)
                time.sleep_ms(100)
        return

    interval = cfg.get("timelapse.interval_seconds", DEFAULT_INTERVAL)
    tl_format = str(cfg.get("timelapse.format", "jpg") or "jpg").lower()
    if tl_format not in ("jpg", "avi"):
        log.warning("timelapse.format %r unknown (jpg|avi); using jpg", tl_format)
        tl_format = "jpg"
    log.info("Timelapse ready. Capturing every %d seconds (%s).", interval, tl_format)

    avi = None
    if tl_format == "avi" and cfg.get("sd.enabled", True):
        avi = TimelapseAvi(cfg)

    try:
        while True:
            try:
                log.info("Capturing timelapse frame...")
                if led.is_available():
                    led.flash(100)

                gc.collect()
                jpeg = cam.capture()

                if not jpeg:
                    log.error("Capture failed, retrying in %d seconds...", interval)
                    time.sleep(interval)
                    continue

                log.info("Captured %d bytes", len(jpeg))

                if cfg.get("sd.enabled", True):
                    try:
                        if avi is not None:
                            avi.add(jpeg)
                        else:
                            sd = SDManager(cfg=cfg)
                            if sd.mount():
                                sd.save_image(jpeg, prefix="timelapse")
                    except Exception as e:
                        log.error("SD save failed: %s", e)

                if connected and cfg.get("webhook.enabled"):
                    url = cfg.get("webhook.url")
                    if url:
                        b64 = image_to_base64(jpeg)
                        if b64:
                            send_webhook_json(url, {
                                "device": "esp32cam-timelapse",
                                "event": "timelapse_frame",
                                "timestamp": time.time(),
                                "image_base64": b64
                            }, timeout=cfg.get("webhook.timeout", 10))
                        del b64
                        gc.collect()

                if mqtt and mqtt.connected:
                    try:
                        mqtt.publish_image("image", jpeg)
                    except Exception as e:
                        log.error("MQTT publish failed: %s", e)

                del jpeg
                gc.collect()

                log.info("Sleeping for %d seconds until next frame...", interval)
                time.sleep(interval)

            except Exception as e:
                log.error("Timelapse loop error: %s", e)
                time.sleep(10)
                gc.collect()
    finally:
        # Runs on Ctrl-C / reset-in-REPL: write the idx1 index so the last
        # segment of the run is properly closed.
        if avi is not None:
            avi.close("stopped")
