# Contributing

## Development setup

The suite targets MicroPython on the ESP32-CAM, but the parts that matter
most (config, quality mapping, MQTT packet building, page encoding) are
importable and testable on a normal CPython host - no hardware needed.

```bash
# run the host test suite (same as CI)
python -m unittest discover -s tests -t .

# syntax-check everything
python -m compileall -q apps lib tools main.py boot.py
```

The lib modules guard their firmware imports, so `esp32cam.camera`,
`esp32cam.camera_async`, `esp32cam.config`, `esp32cam.mqtt`,
`esp32cam.utils`, `esp32cam.ha_discovery`, `esp32cam.httpd`,
`esp32cam.httpd_async`, `esp32cam.sd`, `esp32cam.diagnostics`,
`esp32cam.avi`, `esp32cam.framehub` and `esp32cam.version` import cleanly on
the host. `tests/test_video_recorder.py` goes one step further and imports
`apps/video_app.py` and `apps/timelapse_app.py` by installing empty
stand-ins for `network` and `machine` (nothing from them is executed).
The remaining device-only apps (`setup_app`, `doorbell_app`, `motion_app`,
`tank_app`, the sync streamer) are only AST-parsed, not imported, by the
tests.

## Ground rules

1. **Honest docs.** If you change behavior, update the relevant `.md`
   file in the same change. Claims like "100% reliable" or "production
   ready" are not welcome without evidence; KNOWN_ISSUES.md is the place
   for real limits.
2. **Config keys live in DEFAULTS** (`lib/esp32cam/config.py`) and in
   CONFIGURATION.md. A key that is never read anywhere is a bug - it
   confuses users (the previous release had 38 of them).
3. **Byte-safe HTTP.** Any HTML/JSON you send must get its
   `Content-Length` from the encoded bytes, never from `len(str)`.
4. **No duplicate files.** One implementation per concept; there is no
   "bkp alternate".
5. **Single fallback path.** Apps must not implement their own crash
   fallback; main.py owns that.
6. **Keep the import guards.** Device modules must import on a host
   without the firmware so the test suite keeps working.

## Testing on hardware

Run `tools/check_camera_api.py` on the device first; it prints which
camera modules and methods your firmware exposes. Then exercise the
app mode you touched and watch the serial log - the suite logs mount
choices, quality values and MQTT connections explicitly.

For the HTTP side, run the board test from your computer against the
running board (standard library only, nothing to install):

```bash
python tools/test_board.py --host <board-ip> [--record-seconds 6] [--keep] [--bench]
```

It checks `/api/status`, `/`, `/capture`, `/mjpeg`, records for a few
seconds, verifies the `.avi` in the gallery (`avi_info`), downloads and
deletes it, and exits non-zero on any failure. Run it before and after a
change to the stream, recorder or gallery and paste the `--bench` row into
the README's Performance table if you have measured numbers.

Anything that touches the SD card (`os.statvfs` on the FAT mount, write
timing), the FrameHub pacing or memory use must be verified on a real
board - the host tests cannot see those.

## Pull requests

- One logical change per PR.
- CI (`.github/workflows/static-tests.yml`) must pass: compileall +
  unittest on Python 3.10 and 3.12.
- Update FIXES.md only for behavior changes users can observe.
