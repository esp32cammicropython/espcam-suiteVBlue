# File Structure

## What goes on the device

Upload exactly this layout to the ESP32-CAM's flash filesystem (see
INSTALL.md for tools):

```text
/
├── boot.py                          # stock boot script (no logic)
├── main.py                          # app launcher + crash fallback
├── config.json                      # YOUR configuration: copy config.example.json here and edit
│
├── apps/
│   ├── __init__.py                  # package marker
│   ├── setup_app.py                 # captive portal setup wizard
│   ├── streamer_app.py              # minimal sync streamer (crash fallback)
│   ├── streamer_app_async.py        # full async streamer
│   ├── video_app.py                 # async streamer + background AVI/MJPEG recording
│   ├── doorbell_app.py              # deep-sleep doorbell
│   ├── motion_app.py                # motion watchdog (RGB565, alerts)
│   ├── timelapse_app.py             # interval photography (JPEG or one AVI per run)
│   └── tank_app.py                  # ultrasonic tank monitor
│
└── lib/
    └── esp32cam/
        ├── __init__.py              # package marker / version
        ├── version.py               # VERSION + BUILD_DATE (shown in /api/status and the page footer)
        ├── camera.py                # sync wrapper, 0-100 quality passthrough
        ├── camera_async.py          # async wrapper (acamera, sync fallback)
        ├── framehub.py              # ONE shared capture loop feeding stream clients + recorder
        ├── avi.py                   # MJPEG-in-AVI writer (VLC-ready) + avi_info/jpeg_size
        ├── httpd.py                 # minimal safe-mode server
        ├── httpd_async.py           # full async server & web UI (stream, gallery, record API)
        ├── sd.py                    # singleton SD manager (configurable)
        ├── config.py                # config loader + validation
        ├── board.py                 # board variant definitions
        ├── wifi.py                  # WiFi manager (hostname, NTP hook)
        ├── ntp.py                   # NTP sync + real timezone offset
        ├── led.py                   # flash LED controller
        ├── battery.py               # ADC battery monitor
        ├── diagnostics.py           # RAM/uptime/SD stats aggregator
        ├── mqtt.py                  # MQTT v5 client (auth, keepalive, TLS)
        ├── ha_discovery.py          # Home Assistant discovery publisher
        ├── dns.py                   # captive DNS for the setup portal
        ├── utils.py                 # base64 + webhook helpers
        └── log.py                   # unified logging
```

## What stays in the repository (do NOT upload)

```text
├── config.example.json               # template with placeholders -> copy to config.json on the board
├── LICENSE, README.md, INSTALL.md, ARCHITECTURE.md, CONFIGURATION.md,
│   FILE_STRUCTURE.md, TROUBLESHOOTING.md, KNOWN_ISSUES.md, SECURITY.md,
│   CONTRIBUTING.md, FIXES.md
├── .github/workflows/static-tests.yml   # CI: syntax check + host unit tests
├── tests/                               # host-run unit tests (CPython)
│   ├── test_static_parse.py             # AST-parses every .py in the repo
│   ├── test_camera_quality.py           # quality mapping / passthrough
│   ├── test_config.py                   # defaults, validation, merge
│   ├── test_mqtt_packets.py             # CONNECT/PUBLISH packet bytes
│   ├── test_utils.py                    # URL parsing, base64
│   ├── test_http_pages.py               # byte-safe Content-Length
│   ├── test_avi.py                      # AVI container structure, idx1, power-loss refresh
│   ├── test_framehub.py                 # one capture per tick, drop-oldest, lazy stop/restart
│   └── test_video_recorder.py           # AVI/mjpeg recording, sidecar, space guard, timelapse AVI
└── tools/
    ├── check_camera_api.py              # on-device firmware diagnostic
    └── test_board.py                    # PC-side HTTP check list + --bench against a running board
```

The previous release shipped an identical copy of three source files under
different names, a broken draft of `video_app.py` at the repo root, and a
camera implementation inside a file named `test_camera_constructors.py`.
All of that is gone; `git diff` against the previous tree shows exactly
what was removed (see FIXES.md).
