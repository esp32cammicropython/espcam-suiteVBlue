"""
Async Streamer app: live MJPEG stream + full control panel + diagnostics.

Uses uasyncio with the native async camera capture (acamera) when the
firmware provides it. The launcher (main.py) handles crash fallback to the
sync safe-mode streamer; this app does not duplicate that logic.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

try:
    import asyncio
except ImportError:
    import uasyncio as asyncio
import gc
from esp32cam import get_logger
from esp32cam.board import Board
from esp32cam.camera_async import AsyncCamera
from esp32cam.framehub import FrameHub
from esp32cam.led import LED
from esp32cam.wifi import WiFiManager
from esp32cam.httpd_async import AsyncHTTPServer
from esp32cam.battery import BatteryMonitor
from esp32cam.diagnostics import Diagnostics

log = get_logger("streamer_async")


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
        await cam.init(frame_size=cfg.get("camera.frame_size", "SVGA"),
                       quality=cfg.get("camera.quality", 85),
                       quality_legacy=cfg.get("camera.quality_legacy"))
        cam.apply_image_settings(cfg)
    except Exception as e:
        log.error("Camera init failed: %s", e)
        if led.is_available():
            while True:
                led.flash(100)
                await asyncio.sleep(0.1)
        return

    # One shared capture loop for every stream client (FrameHub).
    frame_hub = FrameHub(cam, min_interval=0.05)
    port = cfg.get("httpd.port", 80)
    server = AsyncHTTPServer(camera=cam, led=led, config=cfg,
                             battery=battery, diagnostics=diagnostics,
                             frame_hub=frame_hub)
    await server.start(port=port)

    log.info("========================================")
    log.info(" READY! Open:  http://%s/", ip_address)
    log.info("========================================")

    try:
        await server.serve_forever()
    except asyncio.CancelledError:
        log.info("Shutting down async server...")
    finally:
        server.stop()
        frame_hub.stop()
        cam.deinit()
        if led.is_available():
            led.off()
        wifi.stop()


def run(cfg):
    """
    Synchronous wrapper to launch the async app.
    Unhandled exceptions propagate to main.py, which switches to the
    safe-mode streamer (single, non-duplicated fallback path).
    """
    try:
        asyncio.run(_run_async(cfg))
    except KeyboardInterrupt:
        log.info("Async app interrupted by user")
