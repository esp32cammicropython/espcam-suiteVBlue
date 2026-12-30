"""
ESP32-CAM Software Motion Detection Application.

Watchdog: compares consecutive QQVGA frames; when the score exceeds the
threshold, a high-resolution JPEG alert is captured and dispatched to the
SD card, a webhook and MQTT (with Home Assistant discovery).

Fixed over v2:
- the battery monitor is constructed correctly (BatteryMonitor(cfg)) and
  read with the methods that actually exist (read_voltage /
  read_percentage). Before, the constructor call raised TypeError and the
  battery never appeared in any alert,
- the watchdog prefers RAW RGB565 frames instead of comparing compressed
  JPEG bytes (whose size varies frame to frame and produces false noise),
  with a documented fallback to JPEG comparison,
- the alert image is captured through deinit/init switches that always
  restore the watchdog afterwards,
- Home Assistant discovery works (the module now exists),
- camera-init failure strobes the flash LED (visible signal) instead of
  exiting silently.
"""

import machine
import time
import gc
from esp32cam import get_logger
from esp32cam.board import Board
from esp32cam.camera import Camera
from esp32cam.led import LED
from esp32cam.wifi import WiFiManager
from esp32cam.utils import image_to_base64, send_webhook_json
from esp32cam.sd import SDManager
from esp32cam.mqtt import MQTTManager
from esp32cam.battery import BatteryMonitor

try:
    from esp32cam.ha_discovery import HADiscovery
    HA_AVAILABLE = True
except ImportError:
    HA_AVAILABLE = False

log = get_logger("motion")

DEFAULT_THRESHOLD = 1500
DEFAULT_COOLDOWN = 10
DEFAULT_CHECK_MS = 500


def calculate_motion_score(frame1, frame2):
    """
    Sum of absolute sampled-byte differences between two frames.
    Works for raw RGB565 frames (meaningful pixel deltas) and, in fallback
    mode, for JPEG frames (noisier).
    """
    length = min(len(frame1), len(frame2))
    score = 0
    for i in range(0, length, 4):
        d = frame1[i] - frame2[i]
        if d < 0:
            d = -d
        score += d
    return score


def _init_camera(cfg, frame_size, pixel_format):
    """Fresh camera init at the requested settings (deinit first)."""
    cam = Camera(None)
    cam.init(frame_size=frame_size,
             quality=cfg.get("camera.quality", 85),
             quality_legacy=cfg.get("camera.quality_legacy"),
             pixel_format=pixel_format)
    cam.apply_image_settings(cfg)
    return cam


def _capture_alert_image(cfg, cam, hi_res):
    """Switch to high-res JPEG, capture one alert frame, return bytes."""
    try:
        cam.deinit()
        gc.collect()
        cam.init(frame_size=hi_res,
                 quality=cfg.get("camera.quality", 85),
                 quality_legacy=cfg.get("camera.quality_legacy"),
                 pixel_format="JPEG")
        cam.apply_image_settings(cfg)
        time.sleep_ms(800)  # sensor stabilization, see KNOWN_ISSUES.md
        gc.collect()
        return cam.capture()
    except Exception as e:
        log.error("Alert capture failed: %s", e)
        return None


def _restore_watchdog(cfg, cam, watchdog_mode):
    """Return the camera to the low-res watchdog state."""
    try:
        cam.deinit()
        gc.collect()
        cam.init(frame_size="QQVGA",
                 quality=cfg.get("camera.quality", 85),
                 quality_legacy=cfg.get("camera.quality_legacy"),
                 pixel_format=watchdog_mode)
    except Exception as e:
        log.error("Could not restore the watchdog (%s); JPEG fallback", e)
        try:
            cam.init(frame_size="QQVGA", pixel_format="JPEG",
                     quality=cfg.get("camera.quality", 85))
        except Exception as e2:
            log.error("Watchdog restore failed entirely: %s", e2)
            raise
    time.sleep_ms(300)
    gc.collect()


def run(cfg):
    log.info("=== Motion Detection App Starting ===")

    board = Board(cfg.get("board.variant", "ai_thinker"))
    led = LED(board, cfg=cfg)

    log.info("Connecting to WiFi...")
    wifi = WiFiManager()
    connected = False
    ssid = cfg.get("wifi.sta.ssid")
    password = cfg.get("wifi.sta.password")
    if ssid and password:
        gc.collect()
        connected = wifi.start_sta(ssid, password, hostname="motion-cam",
                                   timeout=15,
                                   reconnect=cfg.get("wifi.sta.reconnect", True),
                                   sync_ntp=cfg.get("ntp.enabled", True),
                                   ntp_offset=cfg.get("ntp.timezone_offset", 0))
    else:
        log.warning("No WiFi credentials configured; alerts will only be "
                    "saved to the SD card")

    mqtt = None
    if connected and cfg.get("mqtt.enabled", False):
        try:
            mqtt = MQTTManager(cfg)
            if mqtt.connect():
                if HA_AVAILABLE:
                    ha = HADiscovery(mqtt, cfg)
                    ha.publish_camera_discovery()
                    ha.publish_binary_sensor_discovery("Motion", "motion_state")
                    if cfg.get("battery.enabled", False):
                        ha.publish_battery_discovery()
                else:
                    log.info("HA Discovery skipped (module not installed)")
        except Exception as e:
            log.error("MQTT setup failed: %s", e)

    battery = None
    if cfg.get("battery.enabled", False):
        try:
            battery = BatteryMonitor(cfg)
        except Exception as e:
            log.error("Battery monitor init failed: %s", e)

    threshold = cfg.get("motion.threshold", DEFAULT_THRESHOLD)
    cooldown = cfg.get("motion.cooldown_seconds", DEFAULT_COOLDOWN)
    check_ms = cfg.get("motion.check_interval_ms", DEFAULT_CHECK_MS)

    log.info("Motion threshold: %d | Cooldown: %ds", threshold, cooldown)

    cam = Camera(board)
    watchdog_mode = "RGB565"  # raw pixels: a meaningful motion signal
    try:
        gc.collect()
        cam.init(frame_size="QQVGA", pixel_format="RGB565",
                 quality=cfg.get("camera.quality", 85))
    except Exception as e:
        log.warning("RGB565 watchdog unavailable (%s); falling back to "
                    "JPEG comparison (noisier, tune motion.threshold up)",
                    e)
        watchdog_mode = "JPEG"
        try:
            gc.collect()
            cam.init(frame_size="QQVGA", pixel_format="JPEG",
                     quality=cfg.get("camera.quality", 85))
        except Exception as e2:
            log.error("Camera init failed: %s", e2)
            if led.is_available():
                while True:
                    led.flash(100)
                    time.sleep_ms(100)
            return

    log.info("Camera ready. Watching for motion at QQVGA (%s)...",
             watchdog_mode)
    hi_res = cfg.get("camera.frame_size", "SVGA")

    gc.collect()
    prev_frame = cam.capture()
    last_alert_time = 0

    while True:
        try:
            time.sleep_ms(check_ms)
            gc.collect()

            curr_frame = cam.capture()
            if curr_frame is None or prev_frame is None:
                prev_frame = curr_frame
                continue

            score = calculate_motion_score(prev_frame, curr_frame)

            now = time.time()
            if score > threshold and (now - last_alert_time) > cooldown:
                log.info("MOTION DETECTED! (Score: %d)", score)

                if led.is_available():
                    led.flash(200)

                jpeg = _capture_alert_image(cfg, cam, hi_res)

                if jpeg:
                    log.info("Alert image captured (%d bytes)", len(jpeg))

                    batt_voltage = None
                    batt_percent = None
                    if battery:
                        batt_voltage = battery.read_voltage()
                        batt_percent = battery.read_percentage()
                        if batt_voltage is not None:
                            log.info("Battery: %.2fV (%d%%)",
                                     batt_voltage, batt_percent)

                    if cfg.get("sd.enabled", True):
                        try:
                            sd = SDManager(cfg=cfg)
                            if sd.mount():
                                sd.save_image(jpeg, prefix="motion")
                        except Exception as e:
                            log.error("SD save failed: %s", e)

                    if connected and cfg.get("webhook.enabled"):
                        url = cfg.get("webhook.url")
                        if url:
                            b64 = image_to_base64(jpeg)
                            if b64:
                                payload = {
                                    "device": "esp32cam-motion",
                                    "event": "motion_detected",
                                    "timestamp": time.time(),
                                    "image_base64": b64,
                                    "battery_voltage": batt_voltage,
                                    "battery_percent": batt_percent
                                }
                                send_webhook_json(url, payload,
                                                  timeout=cfg.get(
                                                      "webhook.timeout", 10))
                            del b64
                            gc.collect()

                    if mqtt and mqtt.connected:
                        try:
                            mqtt.publish_image("image", jpeg)
                            mqtt.publish("%s/motion_state" % mqtt.prefix,
                                         b"ON")
                            if batt_percent is not None:
                                mqtt.publish("%s/battery" % mqtt.prefix,
                                             str(batt_percent).encode("utf-8"))
                            time.sleep(2)
                            mqtt.publish("%s/motion_state" % mqtt.prefix,
                                         b"OFF")
                        except Exception as e:
                            log.error("MQTT alert failed: %s", e)
                else:
                    log.error("High-res capture returned empty!")

                # Back to the low-res watchdog
                try:
                    _restore_watchdog(cfg, cam, watchdog_mode)
                except Exception:
                    if led.is_available():
                        while True:
                            led.flash(500)
                            time.sleep_ms(200)
                    return

                prev_frame = cam.capture()
                last_alert_time = time.time()

            else:
                prev_frame = curr_frame

        except Exception as e:
            log.error("Motion loop error: %s", e)
            time.sleep(1)
            gc.collect()
