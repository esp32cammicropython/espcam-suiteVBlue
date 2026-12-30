# Troubleshooting

Symptom -> likely cause -> fix. Line numbers change; the log messages quoted
below are stable and searchable. Where a fix says "check the log", the log is
the serial console (Thonny terminal or `mpremote connect <port>`) - see
"Where to find logs" at the end.

## Video and files

| Symptom | Cause | Fix |
|---|---|---|
| **VLC shows a short frozen video / one image** | The file is a raw `.mjpeg` dump (JPEG frames back to back, no container, no index). Players cannot know the frame rate, so they show one frame or a fraction of a second. | Record with the AVI container (default since v2.0.0: `video.container: "avi"`) - the `.avi` carries frame rate and index and plays in VLC/Windows/macOS with the right duration. Existing `.mjpeg` files: play with `ffplay -f mjpeg -framerate 5 file.mjpeg` or convert with `ffmpeg -f mjpeg -framerate 5 -i file.mjpeg -c copy file.avi`. |
| Recording stops early, status shows `stopped_reason: low_space` | The SD card has less than `video.min_free_kb` (default 5 MB) free; the recorder stops gracefully so the file is finalized. | Free space on the card (Gallery -> Delete) or lower `video.min_free_kb`. The recording made so far is complete and playable. |
| Recording stops with `stopped_reason: error`, log shows `Recording write error` | SD card unmounted or rejected a write (loose card, power brown-out, fake card). | Re-seat the card, check the PSU (the flash LED and SD share the 3.3 V rail), try another card. Status keeps `frame_count` of the frames written before the error. |
| `POST /api/video/start` answers `Not enough free space on the SD card` | Free space below `video.min_free_kb`. | As above. |
| `POST /api/video/start` answers `Gallery directory ... not available (SD card not mounted?)` | The SD mount failed at boot or the card was removed. | See "SD card" below. |
| A `.avi` is listed but will not play after a power loss | The header was last re-patched up to `video.header_refresh_s` (default 5 s) before the cut, so the last few frames are not referenced; the file itself is still valid. | Nothing is broken; the file plays up to the last header refresh. Lower `video.header_refresh_s` to trade write overhead for a smaller tail. |
| The `.txt` next to a recording shows a much lower `measured_fps` than `target_fps` | The SD card or WiFi could not keep up; frames were skipped, but the AVI header stores the *measured* rate so the duration is still correct. | Use a faster card, lower `camera.quality` or resolution, or lower the target fps. |

## SD card

| Symptom | Cause | Fix |
|---|---|---|
| Diagnostics show SD **Not mounted**, log shows `Failed to mount SD card` | No card, card not FAT32, or wrong wiring/slot config. | Format the card as FAT32 (FAT16/exFAT are not supported), check `sd.slot` (1 = AI-Thinker SDMMC) and any `sd.sck/mosi/miso/cs` overrides. The manager falls back to the firmware default `SDCard()` and logs which attempt worked. |
| `SD already configured with different settings; reusing the first configuration` | Two components asked for different mount parameters. | Informational; the first successful mount wins. Align `sd.*` settings if you changed them at runtime. |
| Diagnostics show a total size of a few MB on a multi-GB card | Known `os.statvfs` reporting quirk of the ESP-IDF FAT driver. | Ignore; read/write is unaffected. Diagnostics flags it instead of showing a wrong percentage. |
| `SD card low on space (...)` in the log | Card nearly full. | Delete files from the Gallery page or `POST /api/gallery/delete`. |

## Network

| Symptom | Cause | Fix |
|---|---|---|
| WiFi STA failure falling back to AP: log shows `STA connection failed after retries` then `STA failed -> falling back to AP` | Wrong SSID/password, weak signal, or the AP did not answer within 15 s. | Check `wifi.sta.ssid`/`wifi.sta.password` in `/config.json`; move the board closer to the AP. The device is now reachable on the `ESP32CAM-Setup` AP (`http://192.168.4.1`, WPA2 password `wifi.ap.password`, default `esp32cam123`). |
| Page opens but `http://192.168.4.1` asks for a password | Since v2.0.0 the fallback/setup AP is WPA2-protected by default. | Use `wifi.ap.password` from your `config.json` (default `esp32cam123`). |
| The board reboots and comes up as AP after an app crash | The launcher's crash fallback: log shows `App crashed (...) -> safe mode AP streamer`. | The line before it names the exception; fix the cause (usually config or firmware). |

## Camera

| Symptom | Cause | Fix |
|---|---|---|
| **Camera init failure**: flash LED strobes continuously (100 ms on/off) and nothing else happens | `Camera init failed: ...` in the log; typically the wrong firmware (no `camera`/`acamera` module) or a loose ribbon cable. | Flash the cnadler86 firmware (INSTALL.md step 1), re-seat the camera ribbon (gold pins toward the board on AI-Thinker), run `import check_camera_api` on the device. |
| `capture()` returns None, log shows `Capture returned None (timeout)` | Sensor not ready yet or brown-out on the 3.3 V rail with the LED on. | Wait a second after boot; power from a stable 5 V source; set `led.flash_on_capture: false`. |
| Colors look wrong after changing a `camera.*` tuning key | Not every firmware implements every sensor attribute; unknown keys are skipped with a debug log. | Reset the key to its default. |

## Stream

| Symptom | Cause | Fix |
|---|---|---|
| **Stream stutter** (frames arrive in bursts) | The sensor cannot deliver the requested resolution/quality at the stream rate, or SD writes compete with the WiFi transmit buffer while recording. | Lower `camera.frame_size` or `camera.quality`; record at a lower fps (`{"fps": 5}` in the Start Video request); use a faster SD card. All clients share one capture loop (FrameHub), so closing extra stream tabs does not change the camera rate - the rate is set by the fastest consumer. |
| Stream freezes for a few seconds while a recording starts | The AVI header is written and the SD card is spun up; a slow card blocks the event loop briefly. | Normal; use a faster card if it bothers you. |
| `/mjpeg` answers `503 Camera not available` | Camera not initialized. | See "Camera init failure" above. |

## Where to find logs

- **Serial console**: every module logs with a timestamp, level and module
  prefix, e.g. `[2026-01-01 10:00:00.123] [ERROR] [sd] Failed to mount SD card: ...`.
  Open it with Thonny (View -> Shell) or `mpremote connect /dev/ttyUSB0`.
  Press RST to watch a full boot.
- **On the device**: `GET /api/diagnostics` (RAM, SD, WiFi, uptime) and
  `GET /api/video/status` (`frame_count`, `measured_fps`, `stopped_reason`).
- **Recording sidecar**: `<name>.txt` next to every `.avi`/`.mjpeg` in
  `/sd/captures` with start time, container, target and measured fps, frames,
  bytes, size and the stop reason.
- **From a PC**: `python tools/test_board.py --host <ip>` turns the HTTP
  surface into a PASS/FAIL list and exits non-zero on the first failing area.
