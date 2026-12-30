"""
SD Card Manager for ESP32-CAM.

Uses a module-level singleton so the card is initialized exactly once no
matter how many apps/components call it (the v2 "Singleton" idea, kept and
made configurable).

Changes from v2:
- Mount parameters are configurable via config.json (sd.slot, sd.sck,
  sd.mosi, sd.miso, sd.cs, sd.freq). The default (slot=1, no pin overrides)
  is the plain SDMMC slot-1 wiring of the AI-Thinker. In 1-bit mode the
  card leaves GPIO 4, 12 and 13 free for peripherals.
- The gallery directory is honoured for saves AND listings (previously the
  directory argument was silently ignored and hard-coded to /sd/captures).
- The fallback chain is explicit and logged: configured pins -> plain
  slot-1 SDMMC -> firmware default.
"""

import os
import time
import gc
from .log import get_logger

log = get_logger("sd")

# Module-level singleton state
_is_mounted = False
_sd_instance = None
_mount_cfg = None


def _build_sdcard():
    """Create the machine.SDCard instance from the given mount config."""
    import machine
    kwargs = {}
    for key in ("sck", "mosi", "miso", "cs"):
        if _mount_cfg.get(key) is not None:
            kwargs[key] = int(_mount_cfg[key])
    if kwargs:
        # SPI-mode style with explicit pins
        kwargs["slot"] = int(_mount_cfg.get("slot", 2))
        if _mount_cfg.get("freq"):
            kwargs["freq"] = int(_mount_cfg["freq"])
        return machine.SDCard(**kwargs)
    # Plain SDMMC slot (AI-Thinker default: slot 1)
    return machine.SDCard(slot=int(_mount_cfg.get("slot", 1)),
                          width=1,
                          freq=int(_mount_cfg.get("freq") or 20000000))


def _ensure_mounted(mount_cfg):
    """
    Internal: guarantee the SD card is mounted safely.

    The first successful configuration wins; later calls with different
    settings reuse the existing mount and log a warning.
    """
    global _is_mounted, _sd_instance, _mount_cfg

    if _is_mounted:
        # Double-check that the OS still sees the mount point
        try:
            os.listdir(mount_cfg["mount_point"])
            return True
        except OSError:
            # It was unmounted or the card is gone; reset state and retry
            _is_mounted = False
            _sd_instance = None

    if _mount_cfg is not None and _mount_cfg != mount_cfg:
        log.warning("SD already configured with different settings; "
                    "reusing the first configuration")

    mount_point = mount_cfg["mount_point"]
    gallery_dir = mount_cfg["gallery_dir"]

    log.info("Mounting SD card...")
    gc.collect()

    # Attempt 1: from config (pins if given, else plain slot)
    # Attempt 2: firmware default SDCard()
    try:
        _mount_cfg = dict(mount_cfg)
        _sd_instance = _build_sdcard()
        os.mount(_sd_instance, mount_point)
        log.info("SD card mounted at %s", mount_point)
    except Exception as e:
        log.warning("Configured SD mount failed (%s), trying firmware "
                    "default...", e)
        try:
            import machine
            _sd_instance = machine.SDCard()
            os.mount(_sd_instance, mount_point)
            log.info("SD card mounted at %s (firmware default)", mount_point)
        except Exception as e2:
            log.error("Failed to mount SD card: %s", e2)
            _is_mounted = False
            return False

    _is_mounted = True

    # Ensure gallery directory exists
    try:
        os.mkdir(gallery_dir)
        log.info("Gallery directory ready at %s", gallery_dir)
    except OSError:
        pass  # already exists

    return True


class SDManager:
    """Public API wrapper around the singleton mount."""

    def __init__(self, cfg=None, mount_point="/sd", gallery_dir="/sd/captures"):
        if cfg is not None:
            mount_point = cfg.get("sd.mount_point", "/sd")
            gallery_dir = cfg.get("sd.gallery_dir", "/sd/captures")
        self.mount_point = mount_point
        self.gallery_dir = gallery_dir

    def _mount_cfg(self):
        # Config comes from the singleton Config() when available so every
        # caller agrees on the same mount settings.
        try:
            from .config import get_config
            cfg = get_config()
            return {
                "mount_point": self.mount_point,
                "gallery_dir": self.gallery_dir,
                "slot": cfg.get("sd.slot", 1),
                "sck": cfg.get("sd.sck"),
                "mosi": cfg.get("sd.mosi"),
                "miso": cfg.get("sd.miso"),
                "cs": cfg.get("sd.cs"),
                "freq": cfg.get("sd.freq", 20000000),
            }
        except Exception:
            return {
                "mount_point": self.mount_point,
                "gallery_dir": self.gallery_dir,
                "slot": 1, "sck": None, "mosi": None, "miso": None,
                "cs": None, "freq": 20000000,
            }

    def mount(self):
        return _ensure_mounted(self._mount_cfg())

    def is_mounted(self):
        return _is_mounted

    def unmount(self):
        global _is_mounted, _sd_instance
        if not _is_mounted:
            return
        try:
            os.umount(self.mount_point)
            _is_mounted = False
            _sd_instance = None
            log.info("SD card unmounted")
        except Exception as e:
            log.error("Failed to unmount SD card: %s", e)

    def list_images(self, limit=50):
        if not _ensure_mounted(self._mount_cfg()):
            return []
        try:
            files = os.listdir(self.gallery_dir)
            valid_files = [
                f for f in files
                if f.lower().endswith((".jpg", ".jpeg", ".mjpeg", ".avi"))
            ]
            valid_files.sort(reverse=True)
            return valid_files[:limit]
        except OSError as e:
            log.error("Failed to list gallery files: %s", e)
            return []

    def image_path(self, prefix="capture"):
        """(filename, filepath) for a new gallery still named
        <prefix>_<YYYYMMDD-HHMMSS>.jpg. Exposed so callers can name a still
        and a matching clip with one timestamp (doorbell) or write the file
        themselves in chunks (async snapshot handler)."""
        t = time.localtime()
        timestamp = "%04d%02d%02d-%02d%02d%02d" % \
            (t[0], t[1], t[2], t[3], t[4], t[5])
        filename = "%s_%s.jpg" % (prefix, timestamp)
        return filename, self.gallery_dir + "/" + filename

    def save_image(self, jpeg_data, prefix="capture", filename=None):
        """Write a still to the gallery; returns the file name or None.
        ``filename`` overrides the generated <prefix>_<timestamp>.jpg name."""
        if not _ensure_mounted(self._mount_cfg()):
            return None
        try:
            if filename:
                filepath = self.gallery_dir + "/" + filename
            else:
                filename, filepath = self.image_path(prefix)

            with open(filepath, "wb") as f:
                f.write(jpeg_data)
            log.info("Saved %s (%d bytes)", filename, len(jpeg_data))
            return filename
        except OSError as e:
            log.error("Failed to save image to SD: %s", e)
            return None

    def get_image_path(self, filename):
        return self.gallery_dir + "/" + filename

    def get_free_space(self):
        if not _is_mounted:
            return 0
        try:
            stat = os.statvfs(self.mount_point)
            return stat[0] * stat[3]
        except Exception:
            return 0

    def get_total_space(self):
        if not _is_mounted:
            return 0
        try:
            stat = os.statvfs(self.mount_point)
            return stat[0] * stat[2]
        except Exception:
            return 0
