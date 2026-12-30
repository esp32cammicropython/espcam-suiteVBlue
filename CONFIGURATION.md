# Configuration Reference

Everything is controlled by `/config.json` on the device. The repository
ships **`config.example.json`** (with placeholders); copy it to `config.json`
on the board and edit it - the board needs `/config.json` to boot into an app
mode. Without it only the Setup Wizard starts. If you prefer the wizard, copy
the file anyway and leave `wifi.sta.ssid` empty: on first boot the device then
opens the `ESP32CAM-Setup` access point where you configure WiFi in the browser.
Every key below also has a default in `lib/esp32cam/config.py` (DEFAULTS),
so sections can be omitted entirely.

`config.json` is in `.gitignore`: keep your real credentials out of git and
never commit them (see SECURITY.md).

A config value that fails validation does **not** brick the boot: the
launcher logs the error and falls back to defaults.

## Application mode

```json
"app": { "mode": "streamer_async" }
```

One of: `streamer_async` (full async UI), `video` (stream + background
recording), `motion`, `doorbell`, `timelapse`, `tank_monitor`, `streamer`
(minimal sync server / crash fallback), `setup`.

## Camera

```json
"camera": {
    "frame_size": "SVGA",
    "quality": 85,
    "quality_legacy": null,
    "hmirror": false,
    "vflip": false
}
```

- `quality`: **0-100, HIGHER = better** (upstream esp32-camera scale;
  85 is the driver default). This is measured directly at the driver -
  no re-mapping.
- `quality_legacy`: optional escape hatch for old 1-63 configs
  (lower = better). When set (1-63), it wins over `quality` and is
  converted (`map_quality`).
- `frame_size`: `QQVGA` ... `QXGA` (whichever the flashed firmware
  supports; JPEG strongly recommended above QVGA).
- The remaining keys (`brightness`, `contrast`, `saturation`,
  `special_effect`, `whitebal`, `awb_gain`, `wb_mode`, `aec2`,
  `aec_value`, `agc_gain`, `gainceiling`, `bpc`, `wpc`, `raw_gma`,
  `lenc`, `dcw`, `colorbar`) are applied best-effort after init; keys the
  firmware does not implement are skipped with a debug log.

The `video` app defaults to QVGA @ 50 when its section omits them;
recording caps at 5 FPS / 300 s per clip via the web UI (both clamped
server-side).

## Video recording (`video` mode)

```json
"video": {
    "container": "avi",
    "header_refresh_s": 5,
    "sidecar": true,
    "min_free_kb": 5120
}
```

- `container`: `"avi"` (default) wraps the JPEG frames in an AVI container that
  VLC/Windows/macOS play with the correct duration; `"mjpeg"` keeps the raw
  frame dump of the previous release (play with ffplay / convert with ffmpeg).
  The file extension follows the container (`.avi` / `.mjpeg`).
- `header_refresh_s`: how often (seconds) the AVI header (frame count, sizes)
  is re-patched while recording. Lower = smaller tail after a power loss,
  more SD writes. `0` disables the periodic patch (not recommended).
- `sidecar`: write `<recording>.txt` next to each recording with start time,
  container, target fps, measured fps, frames, bytes, width x height and the
  stop reason.
- `min_free_kb`: minimum free space (KB) on the SD card. Recording refuses to
  start below this and stops gracefully (`stopped_reason: low_space`) when a
  periodic re-check finds less. Default 5 MB.

## WiFi

```json
"wifi": {
    "mode": "sta",
    "sta": {
        "ssid": "YOUR_WIFI_SSID",
        "password": "YOUR_WIFI_PASSWORD",
        "hostname": "esp32cam",
        "reconnect": true
    },
    "ap": { "ssid": "ESP32CAM-Setup", "password": "esp32cam123", "channel": 1 }
}
```

- Empty `sta.ssid` -> first boot starts the setup AP (captive portal).
- `hostname` is applied via DHCP (visible in your router) and as mDNS
  name (`esp32cam.local` where the firmware supports mDNS).
- `ap.password`: **default `esp32cam123`** (since v2.0.0) so the AP the device
  falls back to is WPA2-protected. The default is public - change it. An
  empty value creates an open AP (see SECURITY.md). Must be at least 8
  characters for WPA2.

## SD card

```json
"sd": {
    "enabled": true,
    "mount_point": "/sd",
    "gallery_dir": "/sd/captures",
    "slot": 1,
    "sck": null, "mosi": null, "miso": null, "cs": null,
    "freq": 20000000
}
```

Default `slot: 1` is the AI-Thinker SDMMC wiring. Set `sck/mosi/miso/cs`
(all of them) to force SPI mode on custom pins; on any mount failure the
manager falls back to the firmware default and logs what it did. In
1-bit mode GPIO 4/12/13 stay free for peripherals. Card must be FAT32.

## LED / diagnostics

```json
"led": { "enabled": true, "gpio": 4, "flash_on_capture": false },
"httpd": { "enabled": true, "port": 80, "expose_secrets": false }
```

`flash_on_capture: true` strobes the white LED on every capture.
`expose_secrets: true` makes `GET /api/config` return passwords (you
almost certainly want this false; see SECURITY.md).

## MQTT

```json
"mqtt": {
    "enabled": false,
    "broker": "",
    "port": 1883,
    "client_id": "esp32cam",
    "user": "",
    "password": "",
    "topic_prefix": "esp32cam",
    "keepalive": 60,
    "tls": false
}
```

- Credentials are sent in the CONNECT packet; brokers requiring auth work.
- `keepalive`: the client sends PINGREQ when idle > 3/4 of this, so
  brokers do not drop the connection between events.
- `tls: true` -> use port 8883 typically; encryption without certificate
  verification (no CA bundle on device).
- Topics: `<topic_prefix>/image` (JPEG), `<topic_prefix>/motion_state`
  (ON/OFF), `<topic_prefix>/battery`, `<topic_prefix>/event`, plus Home
  Assistant discovery under `homeassistant/...` (retained).

## Webhook

```json
"webhook": { "enabled": false, "url": "", "timeout": 10 }
```

POSTs JSON with the event and a base64 image to `url`. Supports
`https://` (encrypted, not certificate-verified).

## Battery

```json
"battery": { "enabled": false, "adc_pin": 13, "divider_ratio": 2.0,
             "min_voltage": 3.0, "max_voltage": 4.2, "low_threshold": 20 }
```

Your hardware needs a voltage divider into the ADC pin. `adc_pin` default
13 assumes the classic 1-bit-SD wiring; on other wirings pick a genuinely
free GPIO (see KNOWN_ISSUES.md section 1).

## Per-app sections

```json
"motion":     { "threshold": 1500, "cooldown_seconds": 10, "check_interval_ms": 500 },
"timelapse":  { "interval_seconds": 300, "format": "jpg", "playback_fps": 15 },
"doorbell":   { "wake_gpio": null, "clip_seconds": 5, "cooldown_s": 10,
                "send_photo": false, "mqtt_topic": "esp32cam/doorbell" },
"tank_monitor": { "use_ultrasonic": false, "trig_pin": 12, "echo_pin": 13,
                  "sleep_seconds": 21600, "sleep_mode": "light" },
"ntp":        { "enabled": true, "timezone_offset": 0 }
```

- `motion.threshold`: tuned for the raw RGB565 watchdog; raise it if you
  use the JPEG fallback (noisier).
- `timelapse.format`: `"jpg"` (default) saves one JPEG per frame;
  `"avi"` appends every frame of the run to one AVI file in the gallery
  (`timelapse_<timestamp>.avi`, a new file when it reaches ~1.9 GB). SD space
  is watched with `video.min_free_kb`; the sidecar follows `video.sidecar`.
- `timelapse.playback_fps`: frame rate written into the timelapse AVI header
  (default 15). A frame every 300 s plays back as 15 fps motion.
- `tank_monitor.trig_pin/echo_pin`: **must not** be 14/15 (SD CLK/CMD).
  Defaults are 12/13.
- `doorbell.wake_gpio`: GPIO armed with ext0 wake; `null` = wake by RST.
- `doorbell.clip_seconds`: length of the AVI clip recorded after the still
  (default 5, `0` = still only). The clip comes from the shared capture loop
  (`FrameHub`), is saved as `doorbell_<timestamp>.avi` in `sd.gallery_dir`
  and plays in the `/gallery` page. `doorbell.clip_fps` (1-15, default 5)
  is its target frame rate, `doorbell.max_clip_seconds` (default 30) a hard
  upper bound for `clip_seconds`. The file is finalized before deep sleep.
- `doorbell.cooldown_s`: presses closer than this (default 10 s) are ignored;
  the last press is remembered in `<gallery_dir>/doorbell_log.txt`, so the
  cooldown survives deep sleep. `doorbell.log_lines` (default 50) bounds
  that log.
- `doorbell.webhook_url`: webhook for the ring event (default: the global
  `webhook.url` when `webhook.enabled`). The JSON body has `event`,
  `timestamp`, `time`, `file` (still) and `clip`. `doorbell.send_photo`
  (default `false`) additionally POSTs the still as `image/jpeg` in a second
  request; with it the JSON omits the base64 copy of the picture.
- `doorbell.mqtt_topic`: when `mqtt.enabled`, the event JSON is published
  here (default `esp32cam/doorbell`) plus `<mqtt.prefix>/event`, and the
  still as raw JPEG on `<mqtt.prefix>/image` (Home Assistant camera).
- `doorbell.led_ring` (default `true`): three LED blinks when the button is
  pressed, LED on while the camera works, two blinks when done (five on
  error).
- `ntp.timezone_offset`: hours from UTC, fractions allowed (5.5 = IST).
  Filenames and logs use local time when set.

## Sensor tuning quick start

Filenames carry the timestamp, so a conservative recipe:
`frame_size: SVGA`, `quality: 85` for stills; `QVGA/50` for video mode;
for motion leave the watchdog at its QQVGA default and tune
`motion.threshold` by watching the logged scores.
