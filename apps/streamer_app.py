"""
Streamer app: the safe-mode / legacy synchronous option.

Uses the minimal sync server (httpd.py): live MJPEG stream, snapshot, LED
and status. The full control panel (settings, gallery, OTA) requires the
async modes ("streamer_async" or "video").

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import time
import gc
from esp32cam import get_logger
from esp32cam.board import Board
from esp32cam.camera import Camera
from esp32cam.led import LED
from esp32cam.wifi import WiFiManager
from esp32cam.httpd import HTTPServer
from esp32cam.battery import BatteryMonitor
from esp32cam.diagnostics import Diagnostics

log = get_logger("streamer")


def run(cfg):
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

    log.info("Initializing camera...")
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

    port = cfg.get("httpd.port", 80)
    server = HTTPServer(camera=cam, led=led, config=cfg,
                        battery=battery, diagnostics=diagnostics)
    server.start(port=port)

    log.info("========================================")
    log.info(" READY! Open:  http://%s/  (minimal sync UI)", ip_address)
    log.info("========================================")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down...")
    finally:
        server.stop()
        if cam.is_initialized():
            cam.deinit()
        if led.is_available():
            led.off()
        wifi.stop()
