# Installation Guide

This guide walks through flashing the required firmware and uploading the
MicroPython files to an AI-Thinker ESP32-CAM.

## 1. Flash the required firmware

This suite **requires** the modern `cnadler86/micropython-camera-API`
firmware. Older builds (e.g. the 2022 lemariva fork) will not work - the
API differs.

Firmware project: <https://github.com/cnadler86/micropython-camera-API>
(releases contain precompiled board images; `AI_THINKER` is a supported
board, and the project targets MicroPython v1.29 / ESP-IDF 5.5.x).

### Option A: Web flasher

1. Go to <https://esp.huhn.me/>.
2. Connect the ESP32-CAM through a reliable USB-to-serial adapter
   (GPIO 0 pulled LOW puts the board into boot mode).
3. Select the AI-Thinker ESP32-CAM profile and pick the `AI_THINKER`
   `.bin` from the cnadler86 releases page.
4. Flash.

### Option B: Command line (esptool)

1. Download `firmware-ESP32_GENERIC_AI_THINKER-*.bin` from the
   [cnadler86 releases page](https://github.com/cnadler86/micropython-camera-API/releases).
2. Boot mode: hold GPIO 0 to GND, press RST, release GPIO 0.
3. Erase and flash (erase is **required** when switching firmware):

```bash
esptool.py --chip esp32 --port /dev/ttyUSB0 erase_flash

esptool.py --chip esp32 --port /dev/ttyUSB0 --baud 460800 \
  write_flash -z 0x1000 firmware-ESP32_GENERIC_AI_THINKER-*.bin
```

> The flash offset differs by board build; check the release notes of the
> exact `.bin` you downloaded if the device fails to boot.

## 2. Upload the code

Upload to the device filesystem **exactly** as laid out in
[FILE_STRUCTURE.md](FILE_STRUCTURE.md):

- `boot.py`, `main.py` to the root (`/`)
- `config.json` to the root (`/`) - **create it first**: copy
  `config.example.json` to `config.json` and edit it (step 3)
- the `apps/` folder (9 files)
- the `lib/esp32cam/` folder (21 files)

Do **not** upload `tests/`, `tools/`, the `.github/` folder or the `.md`
docs - they are for development and GitHub only.

Recommended tools:

- **Thonny** (easiest): Tools -> Options -> Interpreter -> MicroPython
  (ESP32), then upload files/folders.
- **mpremote**:

```bash
mpremote cp -r apps lib/esp32cam :/
mpremote cp main.py boot.py config.json :/
```

> The web UI upload endpoint is limited to ~64 KB and intended for
> `config.json`-sized files only. Python code goes in with Thonny or
> `mpremote`.

## 3. Configure

**The board reads `/config.json` at boot.** Copy `config.example.json` to
`config.json` on the board (rename the copy, keep `config.example.json` in
the repository unchanged) and edit at least:

```json
"wifi": {
    "sta": { "ssid": "YOUR_WIFI_SSID", "password": "YOUR_WIFI_PASSWORD" },
    "ap":  { "password": "YOUR_AP_PASSWORD" }
}
```

Without `/config.json` on the board the launcher starts the Setup Wizard
instead of the configured app mode, so nothing else works until the file is
there. `config.json` is gitignored: never commit your real credentials.

Two ways to configure, both work:

- **Setup portal**: copy the template with `wifi.sta.ssid` left **empty**.
  On first boot the device starts an AP named `ESP32CAM-SETUP`. Join it and
  open `http://192.168.4.1`, then set SSID, password and mode on the setup
  page. The device saves `/config.json` and reboots. (The setup AP is open
  by design - see SECURITY.md; the AP the device falls back to later is
  WPA2-protected with `wifi.ap.password`, default `esp32cam123`.)
- **Manual**: edit `config.json` before uploading - see
  [CONFIGURATION.md](CONFIGURATION.md).

## 4. Reboot and verify

1. Press RST.
2. Watch the serial console (Thonny terminal or
   `mpremote connect /dev/ttyUSB0`): after WiFi connects it prints the IP.
3. Open `http://<that-ip>/` in a browser - the page footer shows the suite
   version (`GET /api/status` returns `version` and `build`).
4. If something is off, run the diagnostic on the device:
   `import check_camera_api` (file lives in `tools/`).

### Board test from a PC

`tools/test_board.py` runs the whole HTTP surface of a running board from
your computer (Python 3, standard library only) and prints PASS/FAIL per
check:

```bash
python tools/test_board.py --host 192.168.1.50                # full check list, 6 s recording
python tools/test_board.py --host 192.168.1.50 --keep          # keep the downloaded .avi
python tools/test_board.py --host 192.168.1.50 --bench         # + stream fps over 5 s, markdown row
```

Checks: `GET /api/status` (version), `GET /`, `GET /capture` (JPEG SOI),
`GET /mjpeg` (>= 3 frames), record start/stop with `frames > 0`,
`GET /api/gallery` lists the file, download (an `.avi` is verified with
`esp32cam.avi.avi_info`), delete (unless `--keep`). Exit code 1 on any
failure, so it can gate a release.

## Troubleshooting

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for the full symptom -> cause ->
fix list. The most common ones:

| Symptom | Likely cause |
|---|---|
| Device starts the `ESP32CAM-SETUP` AP instead of the app | no `/config.json` on the board - copy `config.example.json` to `config.json` and edit it |
| Camera init failed on boot / LED strobes | wrong firmware flashed - see step 1 |
| No IP in serial console | wrong WiFi credentials; device falls back to the `ESP32CAM-Setup` AP |
| SD card "Not mounted" in diagnostics | card must be FAT32; check `sd.*` settings |
| Browser shows a broken/cut-off page | firmware older than the one this suite requires |
| VLC shows a frozen image for a recording | raw `.mjpeg` file - use `video.container: avi` (default) or convert with ffmpeg |
