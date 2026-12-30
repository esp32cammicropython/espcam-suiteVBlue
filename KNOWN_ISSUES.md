# Known Issues & Design Trade-offs

This document tracks real, current limitations. Nothing here is aspirational
marketing; if something is listed, it behaves that way in the code.

## 1. Hardware & memory limits

- **Resolution limits (classic ESP32)**: the AI-Thinker board has 4 MB of
  PSRAM. Capturing UXGA (1600x1200) or higher in raw RGB/YUV formats will
  hit Out-Of-Memory. **Always use JPEG for resolutions above QVGA.**
  Raw RGB565 is used only for the QQVGA motion watchdog (~38 KB/frame).
- **SD card `os.statvfs` quirk**: the ESP-IDF FAT32 driver can report
  suspiciously small total sizes (e.g. 2 MB). This is a known firmware
  reporting issue; read/write functionality is unaffected. The diagnostics
  page detects and flags it instead of showing a wrong number.
- **First-boot sensor stabilization**: on resolution switches the sensor
  needs ~500-800 ms. The motion app includes these delays; do not remove
  them.
- **GPIO budget (AI-Thinker)**: free pins are scarce. With the default
  1-bit SD mode: GPIO 4 = flash LED, 12/13 = free (default tank sensor /
  battery ADC pins), 14/15 = SD CLK/CMD, 2 = SD D0, 0 = boot-strap.
  GPIO 16 is reserved by PSRAM - do not use it.

## 2. Browser & file format

- **Raw `.mjpeg` files are not `<video>`-playable in Chrome/Edge** and VLC
  shows them as one frozen image or a fraction of a second: they are JPEG
  frames back to back with no container, so no player knows the frame rate.
  Since v2.0.0 the recorder therefore writes **AVI** by default
  (`video.container: "avi"`). To keep raw files, set `"mjpeg"` and play them
  with `ffplay -f mjpeg -framerate 5 file.mjpeg` or convert them with
  `ffmpeg -f mjpeg -framerate 5 -i file.mjpeg -c copy file.avi`
  (see TROUBLESHOOTING.md).
- **AVI practical limit ~2 GB per file.** The `idx1` chunk offsets and the RIFF
  sizes are 32-bit; the timelapse writer rolls over to a new file at ~1.9 GB.
  The `video` recorder is additionally capped at 300 s per clip, which stays
  far below that limit at QVGA/SVGA frame sizes.
- **Frames may be dropped under SD pressure, but the duration stays correct.**
  The recorder writes whatever the card accepts and stores the *measured*
  frame rate in the AVI header at `finalize()`, so players show the real
  elapsed time instead of a too-short clip. The `.txt` sidecar lists
  `target_fps` and `measured_fps` side by side.
- **A power loss loses the frames since the last header refresh**
  (`video.header_refresh_s`, default 5 s): the file plays, the last few
  frames are not referenced by the header. `finalize()` always patches the
  header on a normal stop.
- **MJPEG stream load**: every stream tab now shares ONE capture loop
  (FrameHub), so extra viewers cost WiFi bandwidth, not camera time. A
  slow client never delays the others - it just receives fewer frames.

## 3. Web server

- **No HTTP authentication - in STA mode the stream, snapshots, gallery,
  upload and reboot endpoints are open to anyone who can reach the IP.**
  This is a known limitation, not an oversight: adding sessions and
  password hashing is a feature decision this suite has not made (see
  FIXES.md). Run the camera on a trusted LAN or a dedicated IoT VLAN with
  client isolation, do not port-forward it, and put an authenticating
  reverse proxy or VPN in front if you need remote access. The AP the device
  falls back to is WPA2-protected by default (`wifi.ap.password`, default
  `esp32cam123`); the first-boot setup wizard AP is open by design. See
  [SECURITY.md](SECURITY.md) for the full audit.
- **OTA upload is for small files (~64 KB max).** It exists for
  `config.json`. Python code must be pushed with Thonny/`mpremote`.
- **Sync streamer is minimal by design.** The `streamer` mode (and the
  crash fallback) serves stream/snapshot/status only - no settings, no
  gallery. Use `streamer_async` or `video` for the full UI.

## 4. Networking

- **MQTT is QoS 0** (at-most-once). The client now sends credentials,
  pings on idle and retries a failed publish once, but a broker restart
  mid-publish can still drop a frame. If you need delivery guarantees,
  poll the HTTP API instead.
- **TLS without certificate verification** (webhooks and MQTT when
  `tls: true`): the device has no CA bundle, so traffic is encrypted but
  the server is not authenticated. See [SECURITY.md](SECURITY.md).
- **Deep-sleep teardown order matters**: apps that call
  `machine.deepsleep()` must `cam.deinit()` and `wifi.stop()` first
  (doorbell/tank do this). Custom apps should mirror the sequence.

## 5. Async semantics (honest version)

- With the cnadler86 firmware, capture is genuinely non-blocking.
- Without `acamera` (older firmware), the async apps still work but
  capture blocks the event loop; the server only interleaves *between*
  frames. ARCHITECTURE.md section 2 has the details.
- The motion app is deliberately synchronous: it is headless, and a
  blocking loop is simpler and cheaper there.
