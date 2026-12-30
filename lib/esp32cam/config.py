"""
Configuration management for ESP32-CAM Suite.

Loads JSON config from flash or SD, merges with defaults, validates.

The DEFAULTS table is the single source of truth and now matches what the
apps actually read (the v2 table still contained power/ota sections and
leaked quality=12 on the legacy scale while validation demanded 0-100).

If validation fails (typo, out-of-range value), the config falls back to
DEFAULTS with a loud error instead of raising out of load() and bricking
the boot.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import json
import os
from .log import get_logger

log = get_logger("config")


def _file_exists(path):
    """Check if a file exists (MicroPython-compatible)."""
    try:
        os.stat(path)
        return True
    except OSError:
        return False


APP_MODES = ("streamer", "streamer_async", "video", "doorbell", "motion",
             "timelapse", "tank_monitor", "setup")

# Default configuration
DEFAULTS = {
    "app": {
        "mode": "streamer_async",
    },
    "board": {
        "variant": "ai_thinker",
    },
    "wifi": {
        "mode": "sta",
        "sta": {
            "ssid": "",           # empty -> first boot starts the Setup Wizard
            "password": "",
            "hostname": "esp32cam",
            "reconnect": True,
        },
        "ap": {
            "ssid": "ESP32CAM-Setup",
            # Non-empty so the fallback/setup AP is WPA2-protected by
            # default (SECURITY.md). Change it; it is public in the repo.
            "password": "esp32cam123",
            "channel": 1,
        },
    },
    "camera": {
        "frame_size": "SVGA",
        "quality": 85,           # 0-100, HIGHER = better (upstream scale)
        "quality_legacy": None,  # 1-63, lower = better (old firmware scale)
        "brightness": 0,
        "contrast": 0,
        "saturation": 0,
        "special_effect": 0,
        "whitebal": True,
        "awb_gain": True,
        "wb_mode": 0,
        "aec2": True,
        "aec_value": 0,
        "agc_gain": 0,
        "gainceiling": 0,
        "bpc": True,
        "wpc": True,
        "raw_gma": True,
        "lenc": True,
        "hmirror": False,
        "vflip": False,
        "dcw": True,
        "colorbar": False,
    },
    "led": {
        "enabled": True,
        "gpio": 4,
        "flash_on_capture": False,
    },
    "httpd": {
        "port": 80,
        "expose_secrets": False,  # True -> /api/config also returns passwords
        "gc_interval_s": 30,     # idle-time gc.collect() period (0 = off)
    },
    "stream": {
        "fps": 15,               # MJPEG stream pace: 1..30, see stream.fps
    },
    "mqtt": {
        "enabled": False,
        "broker": "",
        "port": 1883,             # 8883 when tls: true
        "client_id": "esp32cam",
        "user": "",               # actually sent in CONNECT now
        "password": "",           # actually sent in CONNECT now
        "topic_prefix": "esp32cam",
        "keepalive": 60,          # PINGREQ is sent when idle > 0.75 x keepalive
        "tls": False,             # no certificate verification (see SECURITY.md)
    },
    "webhook": {
        "enabled": False,
        "url": "",
        "timeout": 10,
    },
    "sd": {
        "enabled": True,
        "mount_point": "/sd",
        "gallery_dir": "/sd/captures",
        "slot": 1,                # SDMMC slot 1 = the AI-Thinker wiring
        "sck": None,              # optional SPI-mode pin overrides
        "mosi": None,
        "miso": None,
        "cs": None,
        "freq": 20000000,
    },
    "battery": {
        "enabled": False,
        "adc_pin": 13,            # free only in 1-bit SD mode; see CONFIGURATION.md
        "divider_ratio": 2.0,
        "min_voltage": 3.0,
        "max_voltage": 4.2,
        "low_threshold": 20,
    },
    "doorbell": {
        "wake_gpio": None,
        "clip_seconds": 5,         # AVI clip per ring (0 = off)
        "clip_fps": 5,             # 1..15 target frame rate of the clip
        "max_clip_seconds": 30,   # hard upper bound for clip_seconds
        "cooldown_s": 10,          # presses closer than this are ignored
        "webhook_url": "",        # per-app webhook (else webhook.url when enabled)
        "send_photo": False,       # also POST the still as image/jpeg
        "mqtt_topic": "esp32cam/doorbell",  # JSON event topic (MQTT enabled)
        "log_lines": 50,           # doorbell_log.txt keeps this many events
        "led_ring": True,          # LED blink pattern on a press
    },
    "tank_monitor": {
        "use_ultrasonic": False,
        "trig_pin": 12,           # GPIO 14/15 were the SD clock/cmd lines - moved
        "echo_pin": 13,
        "sleep_seconds": 21600,
        "sleep_mode": "light",
    },
    "motion": {
        "threshold": 1500,
        "cooldown_seconds": 10,
        "check_interval_ms": 500,
    },
    "timelapse": {
        "interval_seconds": 300,
        "format": "jpg",         # "jpg" = one JPEG per frame, "avi" = one AVI per run
        "playback_fps": 15,       # frame rate written into the timelapse AVI header
    },
    "video": {
        "container": "avi",      # "avi" = MJPEG-in-AVI (VLC-ready), "mjpeg" = raw frames
        "header_refresh_s": 5,    # AVI header re-patch interval (power-loss safety)
        "sidecar": True,          # write <recording>.txt with the recording facts
        "min_free_kb": 5120,      # refuse to start / stop recording below this
    },
    "ntp": {
        "enabled": True,
        "timezone_offset": 0,     # hours, fractions allowed (e.g. 5.5)
    },
}


class ConfigError(Exception):
    """Configuration error."""
    pass


class Config:
    """
    Configuration manager.

    Loads config from JSON file, merges with defaults, provides access.

    Usage:
        cfg = Config()
        cfg.load("/config.json")
        ssid = cfg.get("wifi.sta.ssid")
        cfg.set("wifi.sta.ssid", "MyNetwork")
        cfg.save()
    """

    def __init__(self):
        self._data = {}
        self._filepath = None

    def load(self, filepath=None):
        """
        Load configuration from JSON file.

        If filepath is None, tries:
        1. /sd/config.json (if SD is mounted)
        2. /config.json (flash)

        If no file exists, uses defaults.
        """
        if filepath:
            self._filepath = filepath
        else:
            # Auto-detect
            if _file_exists("/sd/config.json"):
                self._filepath = "/sd/config.json"
            elif _file_exists("/config.json"):
                self._filepath = "/config.json"
            else:
                log.info("No config file found, using defaults")
                self._data = _deep_copy(DEFAULTS)
                return

        log.info("Loading config from %s", self._filepath)

        try:
            with open(self._filepath, "r") as f:
                user_config = json.load(f)
        except Exception as e:
            log.error("Failed to load config: %s", e)
            log.info("Using defaults")
            self._data = _deep_copy(DEFAULTS)
            return

        # Merge user config over defaults
        self._data = _deep_merge(_deep_copy(DEFAULTS), user_config)

        # Validate; a broken value falls back to defaults instead of
        # raising out of load() and killing the boot (v2 behaviour).
        try:
            self._validate()
        except ConfigError as e:
            log.error("Config validation failed: %s", e)
            log.error("Falling back to default configuration")
            self._data = _deep_copy(DEFAULTS)
            return

        log.info("Config loaded successfully")

    def save(self, filepath=None):
        """Save current configuration to JSON file."""
        path = filepath or self._filepath
        if not path:
            raise ConfigError("No filepath specified")

        try:
            with open(path, "w") as f:
                json.dump(self._data, f)
            log.info("Config saved to %s", path)
        except Exception as e:
            log.error("Failed to save config: %s", e)
            raise ConfigError("Save failed: %s" % e)

    def get(self, key, default=None):
        """
        Get config value by dot-notation key.

        Example: cfg.get("wifi.sta.ssid")
        """
        keys = key.split(".")
        value = self._data

        for k in keys:
            if isinstance(value, dict) and k in value:
                value = value[k]
            else:
                return default

        return value

    def set(self, key, value):
        """
        Set config value by dot-notation key.

        Example: cfg.set("wifi.sta.ssid", "MyNetwork")
        """
        keys = key.split(".")
        data = self._data

        for k in keys[:-1]:
            if k not in data:
                data[k] = {}
            data = data[k]

        data[keys[-1]] = value

    def as_dict(self):
        """Return a deep copy of the configuration as a dictionary."""
        return _deep_copy(self._data)

    def _validate(self):
        """Validate configuration (raises ConfigError on bad values)."""
        # WiFi mode
        mode = self.get("wifi.mode")
        if mode not in ("sta", "ap", "mixed"):
            raise ConfigError("wifi.mode must be 'sta', 'ap', or 'mixed'")

        # STA mode requires SSID
        if mode in ("sta", "mixed"):
            ssid = self.get("wifi.sta.ssid")
            if not ssid:
                log.warning("wifi.sta.ssid is empty (Setup Wizard will run)")

        # App mode: warn only, the launcher falls back gracefully
        if self.get("app.mode") not in APP_MODES:
            log.warning("unknown app.mode %r (valid: %s)",
                        self.get("app.mode"), ", ".join(APP_MODES))

        # Camera quality: 0-100 where HIGHER is better (upstream scale)
        quality = self.get("camera.quality")
        if not isinstance(quality, (int, float)) or isinstance(quality, bool) \
                or not (0 <= quality <= 100):
            raise ConfigError("camera.quality must be 0-100 (higher = better)")

        # Optional legacy quality, converted by resolve_quality()
        legacy = self.get("camera.quality_legacy")
        if legacy is not None and not (1 <= legacy <= 63):
            raise ConfigError("camera.quality_legacy must be None or 1-63")

        # LED GPIO
        led_gpio = self.get("led.gpio")
        if led_gpio is not None and not (0 <= led_gpio <= 39):
            raise ConfigError("led.gpio must be 0-39")

        # HTTP port
        port = self.get("httpd.port")
        if not (1 <= port <= 65535):
            raise ConfigError("httpd.port must be 1-65535")

        # Ultrasonic pins, when used
        if self.get("tank_monitor.use_ultrasonic"):
            for pin_key in ("tank_monitor.trig_pin", "tank_monitor.echo_pin"):
                pin = self.get(pin_key)
                if pin is None or not (0 <= pin <= 39):
                    raise ConfigError("%s must be 0-39" % pin_key)

        # Timelapse / motion sanity
        if self.get("timelapse.interval_seconds", 1) < 1:
            raise ConfigError("timelapse.interval_seconds must be >= 1")
        if self.get("motion.check_interval_ms", 1) < 10:
            raise ConfigError("motion.check_interval_ms must be >= 10")

        # Container/format enums: warn only. Resetting the WHOLE config to
        # defaults over a typo would also wipe the WiFi credentials; the
        # apps fall back to the default format themselves.
        container = self.get("video.container", "avi")
        if container not in ("avi", "mjpeg"):
            log.warning("video.container %r unknown (avi|mjpeg); using avi", container)
        tl_format = self.get("timelapse.format", "jpg")
        if tl_format not in ("jpg", "avi"):
            log.warning("timelapse.format %r unknown (jpg|avi); using jpg", tl_format)
        if self.get("timelapse.playback_fps", 1) < 1:
            log.warning("timelapse.playback_fps must be >= 1; using 15")

        # Stream pace and doorbell clip length: warn only, the apps clamp.
        fps = self.get("stream.fps", 15)
        if not isinstance(fps, int) or not (1 <= fps <= 30):
            log.warning("stream.fps %r out of range (1-30); using 15", fps)
        if self.get("doorbell.clip_seconds", 5) < 0:
            log.warning("doorbell.clip_seconds must be >= 0 (0 = off); using 0")


def _deep_merge(base, override):
    """Deep merge override into base."""
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def _deep_copy(obj):
    """Deep copy a dict/list structure."""
    if isinstance(obj, dict):
        return {k: _deep_copy(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_deep_copy(item) for item in obj]
    else:
        return obj


# Singleton instance
_config = None


def get_config():
    """Get the global config instance."""
    global _config
    if _config is None:
        _config = Config()
    return _config
