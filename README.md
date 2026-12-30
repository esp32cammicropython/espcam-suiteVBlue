# ESP32-CAM Async Suite

A MicroPython suite for the AI-Thinker ESP32-CAM: live MJPEG streaming,
SD-card video recording, motion detection, a smart doorbell, timelapse and
a water-tank monitor, served from a small async web server.

Built on the maintained [`cnadler86/micropython-camera-API`](https://github.com/cnadler86/micropython-camera-API)
firmware (official Espressif `esp32-camera` driver, MicroPython v1.29,
ESP-IDF 5.5.x). With that firmware the camera capture is genuinely
non-blocking (`await cam.acapture()`), so the web server keeps serving
while frames are captured, and you can stream and record video at the
same time.

## App modes

| Mode | What it does | UI |
|---|---|---|
| `streamer_async` | Live stream + full control panel | Full |
| `video` | Live stream + background MJPEG video recording | Full |
| `motion` | Motion watchdog -> SD / webhook / MQTT alert | none (headless) |
| `doorbell` | Wake, still + AVI clip to SD, log, notify, deep sleep | none (headless) |
| `timelapse` | Photo every N seconds | none (headless) |
| `tank_monitor` | Ultrasonic distance + periodic photo | none (headless) |
| `streamer` | Minimal sync server (also the crash fallback) | Basic |

Mode is set with `app.mode` in `config.json`; every mode reads the same
configuration.

## Key features

- **AVI recordings (VLC-ready)**: the `video` mode records MJPEG-in-AVI
  (`lib/esp32cam/avi.py`) - VLC, Windows and macOS show the true duration and
  can seek; the header is re-patched every few seconds so a power loss still
  leaves a playable file, and each recording gets a `.txt` sidecar with the
  measured frame rate. `video.container: mjpeg` keeps the raw frame dump.
- **Gallery page**: `/gallery` shows the snapshots as thumbnails (click for
  full size) with name, size, date, download and delete; `.avi` / `.mjpeg`
  recordings play right in the page (a small built-in MJPEG player, no
  external libraries, works offline). `GET /api/gallery`,
  `GET /gallery/download?name=...` and `POST /api/gallery/delete` are the
  JSON endpoints behind it.
- **Single shared capture loop** (`lib/esp32cam/framehub.py`): every browser
  tab and the recorder consume frames from ONE camera capture per tick
  instead of each running its own capture loop.
- **Board test tool**: `tools/test_board.py` checks a running board over HTTP
  (status, snapshot, stream, record, gallery, download, delete) and can
  measure the stream frame rate (`--bench`).
- **Modern firmware base**: official `esp32-camera` driver via
  `cnadler86/micropython-camera-API` - no PWDN hacks, no 2022-era forks.
- **True async capture** on that firmware, with an honest synchronous
  fallback documented in [ARCHITECTURE.md](ARCHITECTURE.md).
- **Singleton SD management** with configurable pins, so multiple
  components never collide on the card.
- **Quality that means what it says**: `camera.quality` is 0-100, higher
  is better, matching the upstream driver (the previous release inverted
  it - see [FIXES.md](FIXES.md)).
- **Home Assistant MQTT discovery** (camera, motion binary sensor,
  battery), MQTT auth + keepalive, optional TLS webhooks/MQTT.
- **Honest docs**: [KNOWN_ISSUES.md](KNOWN_ISSUES.md) lists the real
  hardware limits, [TROUBLESHOOTING.md](TROUBLESHOOTING.md) maps symptoms to
  fixes, and [SECURITY.md](SECURITY.md) states plainly that the web server
  has no authentication.

## Verified on

| Item | Value |
|---|---|
| Board | AI-Thinker ESP32-CAM |
| Firmware | [`cnadler86/micropython-camera-API`](https://github.com/cnadler86/micropython-camera-API) (official Espressif `esp32-camera` driver, ESP-IDF 5.5.x) - see [INSTALL.md](INSTALL.md) |
| MicroPython | v1.29 (the version the cnadler86 firmware targets) |
| Suite version | 2.0.0 (build 2026-12-30; also shown by `GET /api/status` and in the page footer) |

## Performance

The numbers below are to be measured on your own board: run
`python tools/test_board.py --host <board-ip> --bench` and paste the row it
prints into this table. SD-card speed, WiFi signal and sensor settings change
them by a factor of two or more, so no figures are shipped here.

| Resolution | Stream fps | Record fps | Notes |
|---|---|---|---|
| measure with `python tools/test_board.py --bench` | measure with `python tools/test_board.py --bench` | measure with `python tools/test_board.py --bench` | 5 s stream sample, 6 s AVI recording at 5 fps target |

## Quick start

1. Flash the precompiled `cnadler86` AI-Thinker firmware - see
   [INSTALL.md](INSTALL.md).
2. Upload the files exactly as laid out in [FILE_STRUCTURE.md](FILE_STRUCTURE.md)
   (Thonny or `mpremote`).
3. **Copy `config.example.json` to `config.json` on the board and edit it**
   (WiFi SSID/password, AP password). The board reads `/config.json` at boot:
   without it only the Setup Wizard starts, no app mode. Alternatively leave
   `wifi.sta.ssid` empty on purpose to use the Setup Wizard: the device then
   opens an AP named `ESP32CAM-SETUP`; connect, open `http://192.168.4.1`, and
   enter your WiFi credentials on the setup page.
4. Navigate to the IP shown in the serial console.
5. Optional: `python tools/test_board.py --host <board-ip>` runs the full
   HTTP check list against the board and exits non-zero on any failure.

Full `config.json` reference: [CONFIGURATION.md](CONFIGURATION.md).

## Doorbell

`app.mode: "doorbell"` turns the board into a doorbell that deep sleeps and
wakes on RST (or on `doorbell.wake_gpio`). One press does, in this order:

1. LED blinks three times (immediate feedback), LED stays on while working.
2. A still is saved to the SD card (`doorbell_<timestamp>.jpg`).
3. A short MJPEG-in-AVI clip follows (`doorbell.clip_seconds`, default 5,
   `0` = off) from the shared capture loop, saved next to the still and
   finalized before sleeping; play it on the `/gallery` page.
4. The event is appended to `captures/doorbell_log.txt` (last 50 lines).
5. The webhook JSON (`event`, `timestamp`, `file`, `clip`) is sent - with
   `doorbell.send_photo: true` the still as `image/jpeg` in a second POST -
   and, when MQTT is enabled, published on `doorbell.mqtt_topic`
   (default `esp32cam/doorbell`). Notifications never delay the capture.

A cooldown (`doorbell.cooldown_s`, default 10 s, remembered across deep
sleep via the log file) ignores a held or bouncing button. All keys and
defaults: [CONFIGURATION.md](CONFIGURATION.md#per-app-sections).

## Documentation

- [INSTALL.md](INSTALL.md) - firmware flashing, file upload, board test
- [CONFIGURATION.md](CONFIGURATION.md) - every config.json key
- [ARCHITECTURE.md](ARCHITECTURE.md) - async design, FrameHub, AVI writer, SD singleton, launcher
- [FILE_STRUCTURE.md](FILE_STRUCTURE.md) - what to upload to the device
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) - symptom -> cause -> fix
- [KNOWN_ISSUES.md](KNOWN_ISSUES.md) - honest hardware/browser limits
- [SECURITY.md](SECURITY.md) - read before exposing this on a network
- [CONTRIBUTING.md](CONTRIBUTING.md) - how to build/test locally
- [FIXES.md](FIXES.md) - changelog (v2.0.0 improvements at the top)

## License

GPL-3.0-or-later - see the [LICENSE](LICENSE) file. (The previous release
claimed GPL-3.0 in every file header but shipped no LICENSE file; that is
fixed here.)
