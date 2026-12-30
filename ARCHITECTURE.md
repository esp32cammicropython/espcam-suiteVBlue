# Architecture & Design Decisions

## 1. Modern camera driver

The suite runs on the `cnadler86/micropython-camera-API` firmware, which
wraps the official Espressif `esp32-camera` C driver. This removes the
manual PWDN-pin hacks and I2C-workaround dance of the 2022-era forks:
`cam.deinit()` releases the sensor cleanly, and `capture()` returns a
memoryview that the suite copies and immediately frees (`free_buffer()`)
to keep RAM pressure low.

`lib/esp32cam/camera.py` maps config keys onto that API and applies the
optional sensor tuning keys (`camera.brightness`, `contrast`, ...) with a
best-effort attribute setter that skips anything the flashed firmware
does not implement.

## 2. Asynchronous execution - what is actually true

Two modes, picked at import time:

- **Native async** (`acamera` module, present in the cnadler86 firmware):
  `AsyncCamera.capture()` awaits `cam.acapture()`. The event loop keeps
  running while the driver waits for a frame, so the web server handles
  other clients during captures. This is genuinely concurrent.
- **Fallback** (no `acamera`): the synchronous camera is wrapped with
  yield points (`await asyncio.sleep(0)`) around the blocking capture.
  The event loop can only run *between* captures, not during them.

The previous release marketed the fallback as "true non-blocking
multitasking". It is not, and the docs no longer claim it. `uasyncio` is
imported as `asyncio` with a `uasyncio` fallback, so the code runs on
current and older MicroPython builds.

## 3. Singleton SD card management

Creating multiple `machine.SDCard` instances causes hardware collisions.
`lib/esp32cam/sd.py` keeps module-level singleton state: the first
successful mount configuration wins, later callers with different
settings reuse it (with a warning), and every `mount()` re-verifies the
OS mount point before trusting cached state. Mount parameters (`slot`,
optional SPI pins, frequency) come from `config.json`; the default is the
plain AI-Thinker SDMMC slot-1 wiring, which leaves GPIO 4, 12 and 13 free
in 1-bit mode for the flash LED, battery ADC and ultrasonic sensor.

## 4. Modular app launcher

`main.py` loads `config.json`, picks `app.mode`, and calls `app.run(cfg)`.
Async apps call `asyncio.run()` internally; the launcher is unaware of
the difference. There is exactly ONE crash-fallback path: a crashing app
raises out of `run()`, the launcher catches it, switches `wifi.mode` to
`ap`, and starts the sync safe-mode streamer. (The previous release
duplicated this fallback inside each app AND in the launcher, and both
led to a server that could not stream - see FIXES.md.)

The sync server (`httpd.py`) is deliberately minimal but functional:
`/mjpeg`, `/capture`, `/api/*`. The full UI (settings, gallery, video
recording, OTA) lives in `httpd_async.py` and is used by the
`streamer_async` and `video` modes.

## 5. Web server hardening

- `Content-Length` is computed from UTF-8 byte length everywhere (the
  pages contain emoji; counting characters truncated responses).
- `GET /api/config` strips passwords unless `httpd.expose_secrets` is
  explicitly true.
- `POST /api/settings` deep-merges over the stored config instead of
  replacing it; an empty password field keeps the stored password.
- `POST /api/upload` parses multipart data in bytes (binary-safe),
  sanitizes the filename, and caps uploads at 64 KB.
- Deleting files is POST-only. The v2.0.0 gallery endpoints
  (`/gallery/download`, `/api/gallery/delete`) accept a bare file name only:
  no `/`, `..`, backslash or NUL, and the path is always built as
  `<gallery_dir>/<name>` so a request can never leave the gallery directory.

## 6. MQTT

`lib/esp32cam/mqtt.py` speaks MQTT v5 over a raw socket to avoid the RAM
cost of a full client library. It sends the configured username/password
in CONNECT, negotiates Maximum Packet Size 20480 so JPEG frames are not
refused, pings the broker when idle (so `connected` stays truthful), and
retries a failed publish exactly once before reporting failure. Home
Assistant discovery (`ha_discovery.py`) publishes retained configs for a
camera entity, the motion binary sensor and optional battery/distance
sensors.

## 7. Time

`ntp.py` syncs via `ntptime` and then actually applies
`ntp.timezone_offset` (fractional hours supported) by rewriting the RTC,
verifying the write by reading it back (two known RTC tuple layouts on
different ports). Timestamps in filenames, logs and MQTT payloads are
therefore local time, not UTC.

## 8. FrameHub - one capture loop for every consumer

Before v2.0.0 every stream client ran its own `while True: await
camera.capture()` loop, and so did the recorder. Three tabs plus a recording
meant four capture loops fighting over the sensor and the event loop.

`lib/esp32cam/framehub.py` replaces that with a single task:

- `FrameHub(camera, min_interval=0.05)` is created once by the app and shared
  by `AsyncHTTPServer(frame_hub=...)` and `VideoRecorder(frame_hub=...)`.
  A server built without a hub creates its own from the camera, so older
  callers keep working.
- `subscribe(interval=None)` returns a subscriber holding an
  `asyncio.Queue(maxsize=1)` and its desired interval. The first subscriber
  starts the loop with `asyncio.create_task`; when the last one unsubscribes
  the loop exits at its next tick, and a later subscriber restarts it lazily.
- Each tick: `jpeg = await camera.capture()` once, then the **same** JPEG
  object is offered to every queue with `put_nowait`. A full queue (slow
  consumer) has its oldest frame dropped with `get_nowait()` before the
  newest is put, so every subscriber always holds the most recent frame and
  the loop never blocks on anybody. Errors from `capture()` are logged and
  followed by a short sleep; a `None` frame is skipped.
- Pacing: `sleep(max(0.01, min_interval_of_subscribers - elapsed))` with
  `time.ticks_ms`/`ticks_diff`, where subscribers without an interval use
  `min_interval`. The hub therefore runs at the fastest rate any consumer
  needs; slower consumers simply drop frames.
- The MJPEG handler (`GET /mjpeg`) subscribes, pulls frames with
  `asyncio.wait_for(queue.get(), 2.0)` (a timeout keeps the connection alive
  when the hub stalls) and unsubscribes in `finally` when the client goes
  away. The recorder does the same with `interval = 1/fps`. The single-shot
  `/capture` endpoint still talks to the camera directly.

The module has no hardware imports (the logger comes from `.log`), so the
host tests drive it with a fake camera (`tests/test_framehub.py`).

## 9. AVI recording lifecycle

`lib/esp32cam/avi.py` stores the camera's JPEG frames byte-for-byte inside a
RIFF AVI container (MJPEG/`MJPG` stream) - no re-encoding, pure Python, only
`struct` and `time`. One recording goes through four phases:

1. **Header** - `AviWriter(path, fps).start()` writes `RIFF`/`AVI `, the
   `avih` main header, `strh`/`strf` (BITMAPINFOHEADER with `MJPG`), the
   `odml/dmlh` extension and an empty `LIST movi`, all with zero sizes. The
   width/height are read from the first frame's SOF marker (`jpeg_size()`)
   and the header is rewritten once before any frame is stored.
2. **Chunks** - every frame is appended as a `00dc` chunk (8-byte header +
   JPEG, word-aligned) and recorded in an in-RAM index (`bytearray`, 16 bytes
   per frame).
3. **Periodic refresh** - every `refresh_s` seconds (config
   `video.header_refresh_s`, default 5) the header fields are patched in
   place: RIFF/movi sizes, total frames, suggested buffer size, `dmlh`.
   After a power loss only the frames since the last patch are missing from
   the header; the file is still playable.
4. **Finalize** - `finalize(fps=measured_fps)` writes the `idx1` index, sets
   the `AVIF_HASINDEX` flag, stores the *measured* frame rate
   (`frame_count / elapsed`) so players show the real duration even when the
   SD card made the recorder skip frames, patches all sizes and closes.

`VideoRecorder._record_loop()` (in `apps/video_app.py`) owns this lifecycle:
`start()` checks the gallery directory and the free SD space
(`os.statvfs`, `video.min_free_kb`) before creating the task; the loop takes
frames from the FrameHub, writes them, re-checks the free space every 25
frames and stops gracefully on `max_duration`, `low_space` or a write error.
The `finally` block is synchronous (no `await`) so a `stop()` via task
cancellation still finalizes the file and writes the `.txt` sidecar. The
`timelapse` app reuses `AviWriter` for `timelapse.format: avi` with the
playback rate from `timelapse.playback_fps` and a roll-over at ~1.9 GB.
