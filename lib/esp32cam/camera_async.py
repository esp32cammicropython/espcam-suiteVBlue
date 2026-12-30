"""
Asynchronous camera wrapper for the ESP32-CAM Suite.

Two modes, chosen at import time:

- Preferred: the firmware's native async camera module (`acamera`) is used
  and frames are taken with `await cam.acapture()`. The uasyncio event loop
  keeps running while the driver waits for the next frame, so the web server
  stays responsive during captures.

- Fallback: if `acamera` is not available, the synchronous camera is wrapped
  with yield points around the blocking capture. The event loop can only run
  BETWEEN captures then, not during them. This is stated honestly in
  ARCHITECTURE.md instead of being marketed as "true async".

Both modes share FRAME_SIZES / resolve_quality() / the sensor-attribute
helpers from the synchronous wrapper (.camera), which imports safely even
without the firmware.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import gc

try:
    import asyncio
except ImportError:
    import uasyncio as asyncio

from .log import get_logger
from .camera import (FRAME_SIZES, DEFAULT_FRAME_SIZE, resolve_quality,
                     map_quality, _set_sensor_attr, _SENSOR_ALIASES)

log = get_logger("camera_async")

# A full gc.collect() on EVERY frame stalled the event loop for every stream
# client (the FrameHub calls capture() 15-20 times a second). Memory is
# reclaimed on demand by MicroPython anyway (a failed allocation triggers a
# collection); one explicit collection every GC_EVERY_FRAMES frames, plus
# init/deinit, keeps the free-RAM reading honest.
GC_EVERY_FRAMES = 300

try:
    from acamera import Camera as NativeAsyncCamera, FrameSize, PixelFormat, GrabMode
    NATIVE_ASYNC_AVAILABLE = True
except ImportError:
    NATIVE_ASYNC_AVAILABLE = False
    try:
        from camera import Camera as SyncCamera, FrameSize, PixelFormat, GrabMode
        SYNC_AVAILABLE = True
    except ImportError:
        SYNC_AVAILABLE = False


class AsyncCameraError(Exception):
    """Async camera operation error."""
    pass


class AsyncCamera:
    """
    Async camera interface.

    With the cnadler86 firmware, capture is genuinely non-blocking
    (`await cam.acapture()`). Without it, capture is synchronous and only
    yields around the call -- functional, but not truly concurrent.
    """

    def __init__(self, board=None):
        self.board = board
        self._initialized = False
        self._cam = None
        self._quality = 85
        self._frame_size = DEFAULT_FRAME_SIZE
        self._native = NATIVE_ASYNC_AVAILABLE
        self._frames = 0            # captures since boot (gc pacing)
        gc.collect()               # once at construction, never per frame

    async def init(self, frame_size=None, quality=None, quality_legacy=None,
                   pixel_format="JPEG", fb_count=1):
        """Initialize the camera asynchronously."""
        if self._initialized:
            log.warning("Camera already initialized")
            return True

        if not (NATIVE_ASYNC_AVAILABLE or SYNC_AVAILABLE):
            raise AsyncCameraError(
                "camera/acamera modules not found. Flash the "
                "cnadler86/micropython-camera-API firmware (see INSTALL.md).")

        if frame_size:
            self._frame_size = frame_size
        self._quality = resolve_quality(quality, quality_legacy)

        log.info("Initializing async camera (%s mode)...",
                 "native acamera" if self._native else "sync fallback")
        await asyncio.sleep(0)

        try:
            self._cam = (NativeAsyncCamera if self._native else SyncCamera)(
                pixel_format=getattr(PixelFormat, pixel_format),
                frame_size=FRAME_SIZES.get(self._frame_size, FrameSize.SVGA),
                jpeg_quality=self._quality,
                fb_count=fb_count,
                grab_mode=GrabMode.WHEN_EMPTY,
            )
            await asyncio.sleep(0)
            self._initialized = True
            log.info("Async camera initialized (%s, quality=%d)",
                     self._frame_size, self._quality)
            return True
        except Exception as e:
            raise AsyncCameraError("Async camera init failed: %s" % e)

    def deinit(self):
        """Deinitialize camera (safe to call from sync code)."""
        if not self._initialized:
            return
        log.info("Deinitializing async camera...")
        try:
            if self._cam is not None and hasattr(self._cam, "deinit"):
                self._cam.deinit()
        except Exception as e:
            log.debug("camera deinit: %s", e)
        self._cam = None
        self._initialized = False
        gc.collect()

    async def capture(self):
        """
        Capture a frame asynchronously. Returns JPEG bytes (or raw frame
        bytes when initialized with pixel_format="RGB565"), or None on
        timeout/failure.
        """
        if not self._initialized or self._cam is None:
            raise AsyncCameraError("Camera not initialized")

        self._gc_tick()
        try:
            if self._native:
                mv = await self._cam.acapture()
            else:
                await asyncio.sleep(0)
                mv = self._cam.capture()
                await asyncio.sleep(0)

            if mv is None:
                log.warning("Capture returned None (timeout)")
                return None

            img_bytes = bytes(mv)
            if hasattr(self._cam, "free_buffer"):
                self._cam.free_buffer()
            return img_bytes
        except Exception as e:
            log.error("Async capture failed: %s", e)
            return None

    def _gc_tick(self):
        """Periodic collection: every GC_EVERY_FRAMES captures."""
        self._frames += 1
        if self._frames % GC_EVERY_FRAMES == 0:
            gc.collect()

    async def set_quality(self, quality):
        self._quality = resolve_quality(quality)
        if self._initialized and self._cam:
            _set_sensor_attr(self._cam, "quality", self._quality)
        await asyncio.sleep(0)

    async def set_frame_size(self, size_name):
        if size_name not in FRAME_SIZES:
            raise ValueError("Unknown frame size %r (supported: %s)"
                             % (size_name, ", ".join(sorted(FRAME_SIZES))))
        self._frame_size = size_name
        if self._initialized and self._cam:
            try:
                self._cam.reconfigure(frame_size=FRAME_SIZES[size_name])
            except Exception as e:
                log.warning("reconfigure(frame_size) failed: %s", e)
        await asyncio.sleep(0)

    async def set_hmirror(self, enable):
        if self._initialized and self._cam:
            _set_sensor_attr(self._cam, "hmirror", bool(enable))
        await asyncio.sleep(0)

    async def set_vflip(self, enable):
        if self._initialized and self._cam:
            _set_sensor_attr(self._cam, "vflip", bool(enable))
        await asyncio.sleep(0)

    def apply_image_settings(self, cfg):
        """Apply camera.* tuning keys from config (see .camera.Camera)."""
        if not self._initialized or self._cam is None:
            return
        cam_cfg = cfg.get("camera", {}) if cfg else {}
        for key, value in cam_cfg.items():
            if key in ("frame_size", "quality", "quality_legacy"):
                continue
            for name in _SENSOR_ALIASES.get(key, (key,)):
                if _set_sensor_attr(self._cam, name, value):
                    break

    def is_initialized(self):
        return self._initialized and self._cam is not None
