"""
Async Video Recorder Application.

Records MJPEG video to the SD card in a background async task, allowing
the live stream and web UI to remain fully responsive. The launcher
(main.py) handles crash fallback to the sync safe-mode streamer.

v2.0.0: recordings go into an AVI container by default (MJPEG-in-AVI, plays
in VLC/Windows/macOS with the correct duration); ``video.container: mjpeg``
keeps the raw frame dump of the previous release. Frames come from the shared
``FrameHub`` (one camera capture per tick for every consumer) - the recorder
never calls ``camera.capture()`` itself.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

try:
    import asyncio
except ImportError:
    import uasyncio as asyncio
import os
import time
import gc
from esp32cam import get_logger
from esp32cam.avi import AviWriter, jpeg_size
from esp32cam.board import Board
from esp32cam.camera_async import AsyncCamera
from esp32cam.framehub import FrameHub
from esp32cam.led import LED
from esp32cam.wifi import WiFiManager
from esp32cam.httpd_async import AsyncHTTPServer
from esp32cam.battery import BatteryMonitor
from esp32cam.diagnostics import Diagnostics

log = get_logger("video_app")

try:
    _ticks_ms = time.ticks_ms            # MicroPython
    _ticks_diff = time.ticks_diff
except AttributeError:                   # CPython (host tests)
    _ticks_ms = lambda: int(time.monotonic() * 1000)
    _ticks_diff = lambda a, b: a - b

# Note: no TimeoutError references here -- it is not a builtin on older
# MicroPython firmware; frames arrive via FrameSubscriber.get().

SPACE_CHECK_FRAMES = 25     # re-check free SD space every N frames written
CONTAINERS = ("avi", "mjpeg")


class VideoRecorder:
    """Background MJPEG/AVI recorder fed by the shared FrameHub."""

    def __init__(self, camera, gallery_dir="/sd/captures", config=None,
                 frame_hub=None):
        self.camera = camera          # only used to build a hub when none is given
        self.gallery_dir = gallery_dir
        self.config = config
        self.frame_hub = frame_hub
        self.is_recording = False
        self.task = None
        self.filename = None
        self.filepath = None
        self.fps = 5
        self.max_duration = 300  # 5 minutes safety limit
        self.container = "avi"
        self.frame_count = 0
        self.measured_fps = 0.0
        self.total_bytes = 0
        self.width = 0
        self.height = 0
        self.stopped_reason = None   # "user" | "max_duration" | "low_space" | "error"
        self.started_at = None
        self._start_ticks = None

    # -- helpers -----------------------------------------------------------
    def _cfg(self, key, default):
        if self.config is not None:
            return self.config.get(key, default)
        return default

    @staticmethod
    def _free_kb(path):
        """Free space in KB below ``path`` (f_bavail * f_frsize), -1 if unknown."""
        try:
            st = os.statvfs(path)
            return (st[1] * st[4]) // 1024
        except OSError:
            return -1

    def _min_free_kb(self):
        try:
            return int(self._cfg("video.min_free_kb", 5120) or 0)
        except (TypeError, ValueError):
            return 5120

    def _container(self):
        container = str(self._cfg("video.container", "avi") or "avi").lower()
        return container if container in CONTAINERS else "avi"

    # -- public API --------------------------------------------------------
    async def start(self, fps=5, duration=300):
        """Start video recording (AVI by default, raw .mjpeg if configured)."""
        if self.is_recording:
            return {"status": "error", "message": "Already recording"}

        fps = max(1, min(int(fps or 5), 30))
        container = self._container()

        # The gallery directory must exist: the SD card is mounted at startup.
        try:
            os.mkdir(self.gallery_dir)
        except OSError:
            pass  # Already exists
        try:
            os.stat(self.gallery_dir)
        except OSError:
            msg = "Gallery directory %s not available (SD card not mounted?)" \
                % self.gallery_dir
            log.error(msg)
            return {"status": "error", "message": msg}

        # Refuse to start on a nearly full card.
        min_free_kb = self._min_free_kb()
        free_kb = self._free_kb(self.gallery_dir)
        if free_kb >= 0 and min_free_kb > 0 and free_kb < min_free_kb:
            msg = "Not enough free space on the SD card: %d KB free, %d KB needed" \
                % (free_kb, min_free_kb)
            log.warning(msg)
            return {"status": "error", "message": msg}
        if free_kb < 0:
            log.warning("Free space on %s unknown (statvfs failed); starting anyway",
                        self.gallery_dir)

        if self.frame_hub is None:
            self.frame_hub = FrameHub(self.camera)

        # Manual timestamp formatting: MicroPython's time module has no
        # time.strftime(), so this is the reliable way.
        t = time.localtime()
        timestamp = "%04d%02d%02d-%02d%02d%02d" % (t[0], t[1], t[2], t[3],
                                                   t[4], t[5])
        self.started_at = t
        self.container = container
        self.filename = "video_%s.%s" % (timestamp, container)
        self.filepath = self.gallery_dir + "/" + self.filename
        self.fps = fps
        self.max_duration = duration
        self.frame_count = 0
        self.measured_fps = 0.0
        self.total_bytes = 0
        self.width = 0
        self.height = 0
        self.stopped_reason = None
        self._start_ticks = _ticks_ms()
        self.is_recording = True

        # Start background recording task
        self.task = asyncio.create_task(self._record_loop())
        log.info("Started recording: %s at %d FPS (max %ds)",
                 self.filename, self.fps, self.max_duration)
        return {"status": "ok", "message": "Recording started",
                "file": self.filename, "container": container}

    async def stop(self):
        """Stop video recording (finalizes the file synchronously)."""
        if not self.is_recording:
            return {"status": "error", "message": "Not recording"}

        log.info("Stopping recording...")
        # The reason must be set before cancelling: the loop's finally block
        # runs on the cancellation and reads it.
        self.stopped_reason = "user"
        self.is_recording = False

        task = self.task
        self.task = None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        log.info("Recording stopped: %s (%s, %d frames)", self.filename,
                 self.stopped_reason, self.frame_count)
        return {"status": "ok", "message": "Recording stopped",
                "file": self.filename, "frames": self.frame_count,
                "stopped_reason": self.stopped_reason}

    def get_status(self):
        """Get current recording status."""
        return {
            "is_recording": self.is_recording,
            "filename": self.filename,
            "fps": self.fps,
            "container": self.container,
            "frame_count": self.frame_count,
            "measured_fps": self.measured_fps,
            "bytes": self.total_bytes,
            "size": "%dx%d" % (self.width, self.height) if self.width else None,
            "stopped_reason": self.stopped_reason,
        }

    # -- recording loop ----------------------------------------------------
    async def _record_loop(self):
        """Background task: take frames from the hub and write them."""
        interval = 1.0 / float(self.fps) if self.fps > 0 else 0.2
        writer = None
        f = None
        sub = None
        reason = None

        log.info("Recording loop started.")

        try:
            if self.container == "avi":
                writer = AviWriter(self.filepath, fps=self.fps,
                                   refresh_s=float(self._cfg("video.header_refresh_s", 5) or 0))
                writer.start()
            else:
                f = open(self.filepath, "wb")   # raw MJPEG: truncate, never append

            sub = self.frame_hub.subscribe(interval)
            min_free_kb = self._min_free_kb()

            while self.is_recording:
                if self.max_duration and \
                        _ticks_diff(_ticks_ms(), self._start_ticks) / 1000.0 >= self.max_duration:
                    reason = "max_duration"
                    break

                # Frames come from the shared hub; never wait forever for one
                # (portable polling get, no wait_for cancellation).
                jpeg = await sub.get(2.0)
                if jpeg is None:
                    continue

                if not jpeg:
                    continue
                try:
                    if writer is not None:
                        writer.write_frame(jpeg)
                        self.total_bytes = writer.total_bytes
                        if not self.width and writer.width:
                            self.width, self.height = writer.width, writer.height
                    else:
                        f.write(jpeg)
                        self.total_bytes += len(jpeg)
                        if not self.width:
                            self.width, self.height = jpeg_size(jpeg)
                except OSError as e:
                    # SD card unmounted / write error: stop, do not crash.
                    log.error("Recording write error: %s", e)
                    reason = "error"
                    break
                self.frame_count += 1
                del jpeg

                # Re-check free space periodically; stop gracefully when low
                # so the file is finalized while the card still accepts writes.
                if self.frame_count % SPACE_CHECK_FRAMES == 0:
                    free_kb = self._free_kb(self.gallery_dir)
                    if free_kb >= 0 and min_free_kb > 0 and free_kb < min_free_kb:
                        log.warning("SD card low on space (%d KB free); stopping recording",
                                    free_kb)
                        reason = "low_space"
                        break
        except asyncio.CancelledError:
            reason = self.stopped_reason or "user"
            log.info("Recording task cancelled (%s)", reason)
            raise
        except Exception as e:
            log.error("Recording error: %s", e)
            reason = "error"
        finally:
            # Synchronous teardown only (no await): also runs on cancellation.
            self._finish(writer, f, sub, reason)

    def _finish(self, writer, f, sub, reason):
        """Finalize the file, update the stats and write the sidecar."""
        if sub is not None:
            try:
                self.frame_hub.unsubscribe(sub)
            except Exception as e:
                log.debug("unsubscribe failed: %s", e)
        elapsed_s = max(0.001, _ticks_diff(_ticks_ms(), self._start_ticks) / 1000.0) \
            if self._start_ticks is not None else 0.001
        try:
            if writer is not None and writer.f is not None:
                writer.finalize(fps=writer.measured_fps())
                self.measured_fps = round(writer.measured_fps(), 2)
                self.total_bytes = writer.total_bytes
                if writer.width:
                    self.width, self.height = writer.width, writer.height
            if f is not None:
                f.close()
                self.measured_fps = round(self.frame_count / elapsed_s, 2)
        except Exception as e:
            log.error("Failed to finalize recording: %s", e)
            reason = "error"
        self.stopped_reason = reason or "user"
        self.is_recording = False
        self.task = None
        self._write_sidecar()
        log.info("Recording finished: %s (%s, %d frames, %.2f fps measured)",
                 self.filename, self.stopped_reason, self.frame_count,
                 self.measured_fps)

    def _write_sidecar(self):
        """Write <recording>.txt next to the file (video.sidecar)."""
        if not self._cfg("video.sidecar", True) or not self.filename:
            return
        base = self.filename.rsplit(".", 1)[0]
        path = self.gallery_dir + "/" + base + ".txt"
        t = self.started_at or time.localtime()
        lines = (
            "start: %04d-%02d-%02d %02d:%02d:%02d" % (t[0], t[1], t[2], t[3], t[4], t[5]),
            "container: %s" % self.container,
            "target_fps: %s" % self.fps,
            "measured_fps: %s" % self.measured_fps,
            "frames: %d" % self.frame_count,
            "bytes: %d" % self.total_bytes,
            "size: %dx%d" % (self.width, self.height),
            "stopped: %s" % self.stopped_reason,
        )
        try:
            with open(path, "w") as fh:
                fh.write("\n".join(lines) + "\n")
            log.info("Sidecar written: %s", path)
        except OSError as e:
            log.warning("Could not write sidecar %s: %s", path, e)


async def _run_async(cfg):
    """The actual async execution loop."""
    board = Board(cfg.get("board.variant", "ai_thinker"))
    led = LED(board, cfg=cfg)
    if led.is_available():
        led.blink(times=2, on_ms=100, off_ms=100)

    battery = BatteryMonitor(cfg)

    log.info("Setting up WiFi...")
    wifi = WiFiManager()
    mode = cfg.get("wifi.mode", "sta")

    if mode == "sta":
        ssid = cfg.get("wifi.sta.ssid")
        password = cfg.get("wifi.sta.password")
        hostname = cfg.get("wifi.sta.hostname", "esp32cam")
        if ssid:
            gc.collect()
            if not wifi.start_sta(ssid, password, hostname=hostname, timeout=15,
                                  reconnect=cfg.get("wifi.sta.reconnect", True),
                                  sync_ntp=cfg.get("ntp.enabled", True),
                                  ntp_offset=cfg.get("ntp.timezone_offset", 0)):
                log.warning("STA failed -> falling back to AP")
                mode = "ap"
        else:
            mode = "ap"

    if mode == "ap":
        wifi.start_ap(cfg.get("wifi.ap.ssid", "ESP32CAM-Setup"),
                      cfg.get("wifi.ap.password", ""),
                      channel=cfg.get("wifi.ap.channel", 1))

    ip_address = wifi.get_ip()
    log.info("Network ready. IP: %s", ip_address)
    if led.is_available():
        led.on()

    diagnostics = Diagnostics(wifi_manager=wifi)

    log.info("Initializing async camera...")
    cam = AsyncCamera(board)
    try:
        gc.collect()
        await cam.init(frame_size=cfg.get("camera.frame_size", "QVGA"),
                       quality=cfg.get("camera.quality", 50),
                       quality_legacy=cfg.get("camera.quality_legacy"))
        cam.apply_image_settings(cfg)
    except Exception as e:
        log.error("Camera init failed: %s", e)
        if led.is_available():
            while True:
                led.flash(100)
                await asyncio.sleep(0.1)
        return

    # Mount the SD card at startup so recording is reliable
    if cfg.get("sd.enabled", True):
        try:
            from esp32cam.sd import SDManager
            sd_manager = SDManager(cfg=cfg)
            sd_manager.mount()
            log.info("SD card mounted and ready for recording")
        except Exception as e:
            log.warning("Failed to mount SD card at startup: %s. "
                        "Recording may fail.", e)

    gallery_dir = cfg.get("sd.gallery_dir", "/sd/captures")

    # ONE capture loop shared by the live stream and the recorder.
    frame_hub = FrameHub(cam, min_interval=0.05)
    video_recorder = VideoRecorder(camera=cam, gallery_dir=gallery_dir,
                                   config=cfg, frame_hub=frame_hub)

    port = cfg.get("httpd.port", 80)
    server = AsyncHTTPServer(camera=cam, led=led, config=cfg,
                             battery=battery, diagnostics=diagnostics,
                             video_recorder=video_recorder,
                             frame_hub=frame_hub)
    await server.start(port=port)

    log.info("========================================")
    log.info(" VIDEO RECORDER READY!")
    log.info(" Open:  http://%s/", ip_address)
    log.info("========================================")

    try:
        await server.serve_forever()
    except asyncio.CancelledError:
        log.info("Shutting down async server...")
    finally:
        if video_recorder.is_recording:
            await video_recorder.stop()
        server.stop()
        frame_hub.stop()
        cam.deinit()
        if led.is_available():
            led.off()
        wifi.stop()


def run(cfg):
    """Synchronous wrapper to launch the async app (see streamer_app_async)."""
    try:
        asyncio.run(_run_async(cfg))
    except KeyboardInterrupt:
        log.info("Video app interrupted by user")
