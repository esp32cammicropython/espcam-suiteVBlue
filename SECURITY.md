# Security Notes

Read this before putting the device on any network you care about.

## Audit (v2.0.0)

What a review of the defaults found, and what was done about it. No
authentication system was added - that is a feature decision, not a fix.

| Finding | Status |
|---|---|
| Default `wifi.ap.password` was empty, so the AP the device falls back to (and any `ap`/`mixed` mode) was **open**. | **Fixed**: default is now `esp32cam123` (`lib/esp32cam/config.py`, documented in CONFIGURATION.md). The value is public - change it in `config.json`. An empty value still creates an open AP if you insist. |
| The web server has **no authentication in STA mode**: stream, snapshots, gallery download/delete, settings, upload and reboot are reachable by anyone who can route to the IP. | **Known limitation, documented** - see "What is open by design" and KNOWN_ISSUES.md. Recommendation: run on a trusted LAN or a dedicated IoT VLAN with client isolation; do not port-forward; use a VPN or an authenticating reverse proxy for remote access. |
| The first-boot **Setup Wizard AP is open** (`apps/setup_app.py` starts `ESP32CAM-SETUP` with no password) and lets anyone who joins it set the WiFi credentials. | **By design, unchanged**: the wizard only runs when no `config.json` exists (or `app.mode: setup`). Avoid it entirely by copying `config.example.json` to `config.json` before boot, or run the wizard in a trusted place; the window closes as soon as the config is saved and the device reboots. |
| The repository shipped `config.json` with the owner's real WiFi credentials. | **Fixed**: the file is now `config.example.json` with placeholders, `config.json` is in `.gitignore`, and a host test asserts the template contains only the placeholder values. |
| Gallery download/delete accepted arbitrary names. | **Fixed**: `/gallery/*` and `/api/gallery/delete` accept a bare file name only (no `/`, `..`, backslash, NUL, leading dot) and always build `<gallery_dir>/<name>`; anything else is a 400/404. |
| `GET /api/config` returned passwords. | Already fixed in the previous release: passwords are blanked unless `httpd.expose_secrets: true`. |
| OTA upload and reboot endpoints are unauthenticated. | Unchanged (see first row). Upload is limited to 64 KB and binary-safe; code should be pushed with Thonny/`mpremote`, not through the web UI on a shared network. |
| TLS for webhooks/MQTT does not verify the server certificate. | Unchanged (RAM: no CA bundle on device) - see below. |

## What is open by design

- **No authentication anywhere.** The web UI, the REST API, snapshot/
  stream endpoints, the gallery (download and delete), file upload and the
  reboot endpoint are reachable by anyone who can reach the device's IP.
  In STA mode that means the whole LAN. This is a known limitation: the
  suite is built for a trusted home LAN or a dedicated IoT VLAN. Do not
  expose it to the Internet.
- `GET /api/config` returns the configuration with passwords **blanked**
  (default). Setting `httpd.expose_secrets: true` returns them verbatim -
  do not enable this on a shared network.
- The AP the device falls back to (`ESP32CAM-Setup`) is WPA2-protected with
  `wifi.ap.password` (default `esp32cam123`, public - change it). An empty
  password creates an open AP. The first-boot Setup Wizard AP is open by
  design (see audit above).
- Deleting files is POST-only, names are validated, but still unauthenticated.

## What this means in practice

- Home LAN / IoT VLAN: acceptable for a hobby camera. Any LAN client can
  reboot the device, read its config (without passwords), watch the stream
  and delete recordings.
- Internet: **do not port-forward.** If you must reach it remotely, put it
  behind a VPN or an authenticating reverse proxy you control.
- Shared/hotel/office networks: treat the device as public.

## MQTT and webhooks

- MQTT credentials from `config.json` are sent to the broker in CONNECT.
  Use broker auth.
- TLS (webhook or MQTT with `tls: true`) encrypts traffic but does **not**
  verify the server certificate: the device has no CA bundle and the
  suite does not ship one (RAM constraints). A man-in-the-middle with
  network control could present their own certificate. If that threat
  model matters, keep these endpoints inside a trusted network segment.

## Secrets in the repository

- The repository ships `config.example.json` with **placeholders only**
  (`YOUR_WIFI_SSID`, `YOUR_WIFI_PASSWORD`, `YOUR_AP_PASSWORD`); `config.json`
  is gitignored and never committed.
- `tools/test_board.py` reads nothing from the device except the public
  status/config endpoints; downloads go to a local temp directory.
- If you keep real credentials in a local copy, keep it out of git
  (`config.json` and `config.local.json` are in `.gitignore`).

## Reporting

This is a hobby-grade project. There is no security release process; if you
find a vulnerability, open an issue with reproduction steps that do
not include real credentials or private network details.
