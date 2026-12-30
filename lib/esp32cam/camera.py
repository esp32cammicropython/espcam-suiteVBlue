"""
High-level camera wrapper for ESP32-CAM using cnadler86/micropython-camera-API.

Quality convention (IMPORTANT -- this fixes the v2 "85 -> 0" bug):
    `camera.quality` in config.json uses the upstream 0-100 scale where
    HIGHER is better (100 = highest JPEG quality), matching the driver.
    Legacy 1-63 values (old lemariva-era firmware, where lower was better)
    are only honoured when the separate `camera.quality_legacy` key is set;
    they are then converted with map_quality(). The value from `quality` is
    never re-mapped: an 85 in config arrives as 85 at the driver.

This module imports cleanly even without the camera firmware (CPython host,
CI, wrong firmware on the device): firmware classes are referenced only when
the import succeeded, so FRAME_SIZES can no longer raise NameError at import
time and drag every app down with it.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import gc
from .log import get_logger

log = get_logger("camera")

# gc.collect() used to run on every capture(); see camera_async.GC_EVERY_FRAMES.
GC_EVERY_FRAMES = 300

# Import the upstream camera API. Guarded: on failure the rest of the module
# still imports (FRAME_SIZES is simply empty and init() explains what to do).
try:
    from camera import Camera as NewCamera, FrameSize, PixelFormat, GrabMode
    NEW_API_AVAILABLE = True
except ImportError:
    NEW_API_AVAILABLE = False
    log.warning(
        "camera API not available - flash the cnadler86/micropython-camera-API "
        "firmware (see INSTALL.md). Camera features are disabled.")

# Frame size mapping (config string -> upstream FrameSize enum). Built
# dynamically so it adapts to whatever the flashed firmware supports.
_SIZE_NAMES = ("QQVGA", "QCIF", "HQVGA", "QVGA", "CIF", "HVGA",
               "VGA", "SVGA", "XGA", "HD", "SXGA", "UXGA", "FHD", "QXGA")

FRAME_SIZES = {}
if NEW_API_AVAILABLE:
    for _name in _SIZE_NAMES:
        _attr = getattr(FrameSize, _name, None)
        if _attr is not None:
            FRAME_SIZES[_name] = _attr

DEFAULT_FRAME_SIZE = "SVGA" if "SVGA" in FRAME_SIZES else "QVGA"

# Alternate attribute/setter names for sensor tuning keys across firmware
# versions. Tried in order by apply_image_settings().
_SENSOR_ALIASES = {
    "whitebal": ("whitebal", "white_bal"),
    "agc_gain": ("agc_gain", "agc"),
    "gainceiling": ("gainceiling", "gain_ceiling"),
    "aec_value": ("aec_value", "aed_value", "aec"),
}


def map_quality(old_quality):
    """
    Convert a legacy 1-63 quality value (lower = better) to the upstream
    0-100 scale (higher = better).  1 -> 100, 63 -> 0.
    """
    if old_quality is None:
        return 85
    old_q = max(1, min(63, int(old_quality)))
    return max(0, min(100, int(100 - ((old_q - 1) / 62.0 * 100))))


def resolve_quality(quality=None, legacy_quality=None):
    """
    Pick the driver quality value from config.

    - `quality` (0-100, higher = better) is used verbatim.
    - `legacy_quality` (1-63, lower = better) wins when set and is converted.
    """
    if legacy_quality is not None:
        return map_quality(legacy_quality)
    if quality is None:
        return 85
    return max(0, min(100, int(quality)))


class CameraError(Exception):
    """Camera operation error."""
    pass


def _set_sensor_attr(cam, name, value):
    """
    Best-effort sensor attribute set.

    Tries the property form (`cam.<name> = value`) first, then the legacy
    `set_<name>(value)` method (deprecated upstream but still present).
    Unknown attributes are skipped with a debug log instead of raising, so
    config keys a given firmware does not implement are simply ignored.
    """
    if value is None:
        return False
    try:
        if hasattr(cam, name):
            setattr(cam, name, value)
            return True
        setter = getattr(cam, "set_" + name, None)
        if callable(setter):
            setter(value)
            return True
        log.debug("sensor attribute %r not supported by this firmware", name)
    except Exception as e:
        log.debug("could not set sensor attribute %r: %s", name, e)
    return False


class Camera:
    """Synchronous camera wrapper with 0-100 quality passthrough."""

    def __init__(self, board=None):
        self.board = board
        self._initialized = False
        self._cam = None
        self._quality = 85
        self._frame_size = DEFAULT_FRAME_SIZE
        self._frames = 0            # captures since init (gc pacing)
        gc.collect()               # once at construction, never per frame

    def init(self, frame_size=None, quality=None, quality_legacy=None,
             pixel_format="JPEG", fb_count=1):
        if self._initialized:
            return True
        if not NEW_API_AVAILABLE:
            raise CameraError(
                "camera module not available. Flash the "
                "cnadler86/micropython-camera-API firmware (see INSTALL.md).")
        log.info("Initializing camera (cnadler86 API)...")

        if frame_size:
            self._frame_size = frame_size
        self._quality = resolve_quality(quality, quality_legacy)

        try:
            # For the AI-Thinker precompiled firmware no pin arguments are
            # needed. fb_count=1 is the safe choice for 4 MB PSRAM.
            self._cam = NewCamera(
                pixel_format=getattr(PixelFormat, pixel_format),
                frame_size=FRAME_SIZES.get(self._frame_size, FrameSize.SVGA),
                jpeg_quality=self._quality,
                fb_count=fb_count,
                grab_mode=GrabMode.WHEN_EMPTY,
            )
            self._initialized = True
            log.info("Camera initialized (%s, quality=%d)",
                     self._frame_size, self._quality)
            return True
        except Exception as e:
            raise CameraError("Camera init failed: %s" % e)

    def deinit(self):
        if not self._initialized:
            return
        log.info("Deinitializing camera...")
        try:
            if self._cam is not None and hasattr(self._cam, "deinit"):
                self._cam.deinit()
        except Exception as e:
            log.debug("camera deinit: %s", e)
        self._cam = None
        self._initialized = False
        gc.collect()

    def capture(self):
        if not self._initialized or self._cam is None:
            raise CameraError("Camera not initialized")

        self._gc_tick()
        try:
            mv = self._cam.capture()
            if mv is None:
                return None

            # Copy into a bytes object and release the driver buffer right
            # away -- the recommended pattern to reduce RAM pressure.
            img_bytes = bytes(mv)
            if hasattr(self._cam, "free_buffer"):
                self._cam.free_buffer()
            return img_bytes
        except Exception as e:
            log.error("Capture failed: %s", e)
            return None

    def _gc_tick(self):
        """Periodic collection: every GC_EVERY_FRAMES captures."""
        self._frames += 1
        if self._frames % GC_EVERY_FRAMES == 0:
            gc.collect()

    def set_quality(self, quality):
        self._quality = resolve_quality(quality)
        if self._initialized and self._cam:
            _set_sensor_attr(self._cam, "quality", self._quality)

    def set_frame_size(self, size_name):
        if size_name not in FRAME_SIZES:
            raise ValueError("Unknown frame size %r (supported: %s)"
                             % (size_name, ", ".join(sorted(FRAME_SIZES))))
        self._frame_size = size_name
        if self._initialized and self._cam:
            try:
                self._cam.reconfigure(frame_size=FRAME_SIZES[size_name])
            except Exception as e:
                log.warning("reconfigure(frame_size) failed: %s", e)

    def set_hmirror(self, enable):
        if self._initialized and self._cam:
            _set_sensor_attr(self._cam, "hmirror", bool(enable))

    def set_vflip(self, enable):
        if self._initialized and self._cam:
            _set_sensor_attr(self._cam, "vflip", bool(enable))

    def apply_image_settings(self, cfg):
        """
        Apply camera.* tuning keys from config (brightness, contrast,
        saturation, whitebal, awb_gain, wb_mode, aec2, aec_value, agc_gain,
        gainceiling, special_effect, lenc, bpc, wpc, raw_gma, dcw,
        colorbar, hmirror, vflip). Keys the firmware does not implement
        are skipped with a debug log.
        """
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
