"""
Async HTTP server for ESP32-CAM using uasyncio.

Provides non-blocking HTTP handling with concurrent MJPEG streaming.
Includes the FULL Control Panel UI PLUS simplified Video Recording on the stream
page and a gallery with thumbnails and an in-browser MJPEG player.

Fixes over the previous version:
- Content-Length now counts UTF-8 BYTES (emoji in the pages used to cut
  off the tail of every response),
- POST bodies are decoded once for the JSON endpoints, while /api/upload
  keeps the raw bytes (binary-safe multipart parsing, filename
  sanitization, 64 KB size limit; the old parser corrupted binary uploads
  and crashed with UnboundLocalError when the filename was missing),
- GET /api/config strips passwords unless httpd.expose_secrets is true,
- /api/settings deep-merges over the stored config instead of replacing
  it (it used to force-enable webhook/MQTT and randomize the client id),
- deleting files is POST-only,
- `import asyncio` with a uasyncio fallback for newer MicroPython.

Responsiveness (v2.0.1):
- no gc.collect() in request handlers or per frame: the camera collects
  every 300 frames and serve_forever() collects periodically at idle time
  (httpd.gc_interval_s),
- static pages are pre-rendered once (class attributes) instead of being
  rebuilt on every request; the gallery only formats the file cards,
- the MJPEG stream writes ONE buffer per frame (header + JPEG + CRLF) and
  subscribes at 1/stream.fps,
- snapshot saves go to the SD card in 8 KB chunks with a yield between
  chunks, so a streaming client never waits for the whole write,
- request headers/body are bounded (32 lines, 64 KB) and a client that
  never finishes its request is closed after 15 s instead of holding one
  of lwIP's few sockets forever,
- the gallery listing is cached for 3 s, takes the file size from
  os.ilistdir where the firmware provides it and derives the timestamp
  from the suite's file names, so a page load costs no os.stat() at all.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

try:
    import asyncio
except ImportError:
    import uasyncio as asyncio
import os
import gc
import json
import time
from .log import get_logger
from .framehub import FrameHub
from .version import VERSION, BUILD_DATE

log = get_logger("httpd_async")

try:
    _ticks_ms = time.ticks_ms            # MicroPython
    _ticks_diff = time.ticks_diff
except AttributeError:                   # CPython (tests and PC tools)
    _ticks_ms = lambda: int(time.monotonic() * 1000)
    _ticks_diff = lambda a, b: a - b

# Subtle version footer shared by every page (applied once at import time
# by _with_footer, see below).
_FOOTER_HTML = ('<p style="text-align:center;color:#888;font-size:12px;margin:20px 0;">'
                'ESP32-CAM Suite v%s</p>' % VERSION)
_GALLERY_EXTS = (".jpg", ".jpeg", ".mjpeg", ".avi")

# Request limits: lwIP on the ESP32 has only a handful of sockets and the
# heap is small, so one broken or hostile client must not be able to hold
# a connection forever or make the server allocate megabytes.
_MAX_HEADERS = 32
_MAX_BODY = 65536            # uploads are for config.json-sized files
_REQ_TIMEOUT_S = 15          # headers + body must arrive within this
_SERVE_TICK_S = 1.0          # serve_forever() idle tick (gc, stop check)
_SNAPSHOT_CHUNK = 8192       # SD write granularity for snapshot saves

# Gallery listing: scanned at most once per _GALLERY_CACHE_S seconds, the
# sorted list is kept and sliced, so ?limit= variants cost nothing extra.
_GALLERY_CACHE_S = 3.0
_GALLERY_CACHE_MS = int(_GALLERY_CACHE_S * 1000)
_GALLERY_DEFAULT_LIMIT = 60
_GALLERY_MAX_LIMIT = 500

# Note: no TimeoutError references here -- it is not a builtin on older
# MicroPython firmware, and the stream path uses FrameSubscriber.get().

# os.ilistdir (MicroPython) yields tuples; CPython only has os.scandir whose
# entries carry .name. The gallery listing works with either.
if hasattr(os, "ilistdir"):
    _ilistdir = os.ilistdir
else:
    _ilistdir = os.scandir

# Which slot of a 3-element os.ilistdir tuple carries the file size. Ports
# differ: (name, type, inode) -- inode is 0 on FAT -- or (name, type, size).
# Decided ONCE per process by comparing with os.stat of a real file, see
# _probe_ilistdir_size().  None = not probed yet, -1 = tuples carry no size.
_ILISTDIR_SIZE_IDX = None


def _with_footer(html):
    """Add the version footer to a page (no-op if </body> is missing).

    Called once per page at import time (the pages are class attributes), not
    on every request."""
    if "</body>" in html:
        return html.replace("</body>", _FOOTER_HTML + "</body>")
    return html


def _probe_ilistdir_size(entry, path):
    """Decide once whether a 3-tuple's third element is the file size (some
    ports) or the inode (0 on FAT): compare it with os.stat of a non-empty
    file. Costs a single os.stat for the first listed media file."""
    global _ILISTDIR_SIZE_IDX
    _ILISTDIR_SIZE_IDX = -1                  # pessimistic: tuples carry no size
    try:
        st = os.stat(path + "/" + entry[0])
    except OSError:
        _ILISTDIR_SIZE_IDX = None             # inconclusive: probe again later
        return
    if st[6] == 0:
        _ILISTDIR_SIZE_IDX = None             # empty file says nothing
    elif entry[2] == st[6]:
        _ILISTDIR_SIZE_IDX = 2


def _days_from_civil(year, month, day):
    """Days since 1970-01-01 of a Gregorian date (Howard Hinnant's
    civil_from_days), integer arithmetic only (MicroPython-friendly)."""
    y = year - 1 if month <= 2 else year
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400                                  # [0, 399]
    mp = month + (-3 if month > 2 else 9)                # March = 0
    doy = (153 * mp + 2) // 5 + day - 1                 # [0, 365]
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy       # [0, 146096]
    return era * 146097 + doe - 719468


def _entry_name_size(entry, path=None):
    """(name, size_or_None) from one os.ilistdir / os.scandir entry.

    size is None when the entry carries none (caller falls back to os.stat
    for that file only)."""
    if isinstance(entry, str):
        return entry, None
    if isinstance(entry, tuple):
        if len(entry) >= 4:
            return entry[0], entry[3]
        if len(entry) == 3:
            if _ILISTDIR_SIZE_IDX == 2:
                return entry[0], entry[2]
            if _ILISTDIR_SIZE_IDX is None and path is not None:
                _probe_ilistdir_size(entry, path)
                if _ILISTDIR_SIZE_IDX == 2:
                    return entry[0], entry[2]
        return entry[0], None
    name = getattr(entry, "name", None)       # CPython DirEntry
    if name is None:
        return None, None
    try:
        return name, entry.stat().st_size
    except OSError:
        return name, None


def _entry_is_dir(entry):
    if isinstance(entry, tuple) and len(entry) > 1:
        return entry[1] == 0x4000
    is_dir = getattr(entry, "is_dir", None)
    try:
        return bool(is_dir()) if is_dir else False
    except OSError:
        return False


class AsyncHTTPServer:
    """Async HTTP server using uasyncio."""

    def __init__(self, camera=None, led=None, config=None, battery=None,
                 diagnostics=None, video_recorder=None, frame_hub=None):
        self.camera = camera
        self.led = led
        self.config = config
        self.battery = battery
        self.diagnostics = diagnostics
        self.video_recorder = video_recorder
        # One shared capture loop for the stream and the recorder. Callers
        # that pre-date the hub keep working: one is built from the camera.
        if frame_hub is None and camera is not None:
            frame_hub = FrameHub(camera)
        self.frame_hub = frame_hub
        self._server = None
        self._running = False
        self._port = 80
        self._sd = None                 # gallery SDManager (mount flag only)
        self._gallery_cache = None      # (ticks_ms, [(name, size, mtime)])

    # -- pre-rendered pages -------------------------------------------------
    # These are built once when the class is defined (constants + footer);
    # serving them costs one encode() per request, no string rebuilding.
    _STATUS_PAGE = _with_footer("""<!DOCTYPE html>
<html>
<head>
    <title>ESP32-CAM Control Panel (Async)</title>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: Arial, sans-serif; margin: 20px; background: #f4f4f9; }
        h1, h2 { color: #333; }
        .card { background: #fff; padding: 20px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); margin-bottom: 20px; }
        button { padding: 10px 20px; margin: 5px; cursor: pointer; background: #007bff; color: white; border: none; border-radius: 4px; font-size: 14px; }
        button:hover { background: #0056b3; }
        button.danger { background: #dc3545; }
        button.danger:hover { background: #c82333; }
        input[type="file"] { margin: 10px 0; }
        #upload-status { margin-top: 10px; font-weight: bold; }
        .top-indicators { position: fixed; top: 10px; right: 10px; display: flex; flex-direction: column; gap: 8px; z-index: 1000; }
        .indicator { background: white; padding: 8px 15px; border-radius: 20px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); font-size: 14px; font-weight: bold; }
        .battery-status.low { color: #dc3545; } .battery-status.ok { color: #28a745; } .battery-status.na { color: #6c757d; }
        .diag-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 15px; margin-top: 15px; }
        .diag-item { background: #f8f9fa; padding: 15px; border-radius: 6px; border-left: 4px solid #007bff; }
        .diag-item.warning { border-left-color: #ffc107; } .diag-item.danger { border-left-color: #dc3545; }
        .diag-label { font-size: 12px; color: #666; text-transform: uppercase; margin-bottom: 5px; }
        .diag-value { font-size: 18px; font-weight: bold; color: #333; }
        .diag-sub { font-size: 11px; color: #888; margin-top: 3px; }
        .async-badge { background: #28a745; color: white; padding: 4px 8px; border-radius: 4px; font-size: 12px; margin-left: 10px; vertical-align: middle; }
    </style>
</head>
<body>
    <div class="top-indicators"><div id="battery-indicator" class="indicator battery-status na">Battery: N/A</div></div>
    <h1>ESP32-CAM Control Panel <span class="async-badge">ASYNC</span></h1>
    
    <div class="card">
        <h2>System Status</h2>
        <div class="diag-grid">
            <div class="diag-item" id="diag-wifi"><div class="diag-label">WiFi</div><div class="diag-value">Loading...</div><div class="diag-sub">Signal: N/A</div></div>
            <div class="diag-item" id="diag-ram"><div class="diag-label">Free RAM</div><div class="diag-value">Loading...</div><div class="diag-sub">Usage: N/A</div></div>
            <div class="diag-item" id="diag-sd"><div class="diag-label">SD Card</div><div class="diag-value">Loading...</div><div class="diag-sub">Used: N/A</div></div>
            <div class="diag-item" id="diag-uptime"><div class="diag-label">Uptime</div><div class="diag-value">Loading...</div><div class="diag-sub">IP: N/A</div></div>
        </div>
    </div>

    <div class="card">
        <h2>Actions</h2>
        <p><a href="/stream" target="_blank"><button>🎥 Live Stream & Video</button></a>
        <a href="/capture" target="_blank"><button>Take Snapshot</button></a>
        <a href="/gallery"><button>Photo/Video Gallery</button></a>
        <a href="/settings"><button>⚙️ Settings</button></a></p>
    </div>

    <div class="card">
        <h2>Controls</h2>
        <p>
            <button onclick="controlLED('on')">LED On</button>
            <button onclick="controlLED('off')">LED Off</button>
            <button onclick="controlLED('flash')">Flash</button>
        </p>
    </div>

    <div class="card">
        <h2>OTA Update & Management</h2>
        <p><em>Upload small files (e.g., config.json). Files save to root (/).</em></p>
        <form id="upload-form">
            <input type="file" id="file-input" required>
            <button type="submit">Upload File</button>
        </form>
        <div id="upload-status"></div>
        <hr>
        <p><button class="danger" onclick="rebootDevice()">Reboot Device</button></p>
    </div>

    <script>
        function updateDiagnostics() {
            fetch('/api/diagnostics').then(r => r.json()).then(d => {
                var wifiEl = document.getElementById('diag-wifi');
                if (d.wifi.connected) {
                    wifiEl.querySelector('.diag-value').innerText = 'Connected (' + d.wifi.mode + ')';
                    wifiEl.querySelector('.diag-sub').innerText = 'Signal: ' + d.wifi.rssi_str + ' | IP: ' + d.wifi.ip;
                    wifiEl.className = 'diag-item';
                } else {
                    wifiEl.querySelector('.diag-value').innerText = 'Disconnected';
                    wifiEl.querySelector('.diag-sub').innerText = 'Mode: ' + d.wifi.mode;
                    wifiEl.className = 'diag-item danger';
                }
                var ramEl = document.getElementById('diag-ram');
                ramEl.querySelector('.diag-value').innerText = d.ram.free_kb + ' KB';
                ramEl.querySelector('.diag-sub').innerText = 'Usage: ' + d.ram.percent_used + '%';
                ramEl.className = 'diag-item ' + (d.ram.percent_used > 90 ? 'danger' : (d.ram.percent_used > 75 ? 'warning' : ''));
                
                var sdEl = document.getElementById('diag-sd');
                if (d.sd.mounted) {
                    sdEl.querySelector('.diag-value').innerText = d.sd.free_str + ' free';
                    sdEl.querySelector('.diag-sub').innerText = 'Used: ' + d.sd.percent_used + '% of ' + d.sd.total_str;
                    sdEl.className = 'diag-item ' + (d.sd.percent_used > 90 ? 'danger' : (d.sd.percent_used > 75 ? 'warning' : ''));
                } else {
                    sdEl.querySelector('.diag-value').innerText = 'Not mounted';
                    sdEl.querySelector('.diag-sub').innerText = 'Insert SD card';
                    sdEl.className = 'diag-item danger';
                }
                var uptimeEl = document.getElementById('diag-uptime');
                uptimeEl.querySelector('.diag-value').innerText = d.uptime_str;
                uptimeEl.querySelector('.diag-sub').innerText = 'IP: ' + d.wifi.ip;
            }).catch(e => console.log('Diagnostics update failed:', e));
        }
        function updateBattery() {
            fetch('/api/battery').then(r => r.json()).then(d => {
                var indicator = document.getElementById('battery-indicator');
                if (d.enabled && d.voltage !== null) {
                    indicator.innerText = '🔋 ' + d.voltage + 'V (' + d.percentage + '%)';
                    indicator.className = 'indicator battery-status ' + (d.low ? 'low' : 'ok');
                } else {
                    indicator.innerText = 'Battery: N/A';
                    indicator.className = 'indicator battery-status na';
                }
            }).catch(e => console.log('Battery update failed:', e));
        }
        updateDiagnostics(); updateBattery();
        setInterval(updateDiagnostics, 5000); setInterval(updateBattery, 10000);

        function controlLED(action) {
            fetch('/api/led', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({action: action}) })
            .then(r => r.json()).then(d => console.log(d));
        }
        document.getElementById('upload-form').addEventListener('submit', function(e) {
            e.preventDefault();
            var fileInput = document.getElementById('file-input');
            var statusDiv = document.getElementById('upload-status');
            var file = fileInput.files[0];
            if (!file) return;
            statusDiv.innerText = 'Uploading ' + file.name + '...'; statusDiv.style.color = 'blue';
            var formData = new FormData(); formData.append('file', file);
            fetch('/api/upload', { method: 'POST', body: formData })
            .then(r => r.json()).then(d => {
                if (d.status === 'ok') { statusDiv.innerText = 'Success! Saved ' + d.filename + '. Reboot to apply.'; statusDiv.style.color = 'green'; }
                else { statusDiv.innerText = 'Error: ' + d.message; statusDiv.style.color = 'red'; }
            }).catch(err => { statusDiv.innerText = 'Upload failed: ' + err; statusDiv.style.color = 'red'; });
        });
        function rebootDevice() {
            if (confirm('Are you sure you want to reboot the device?')) {
                fetch('/api/reboot', { method: 'POST' }).then(function() { alert('Rebooting...'); }).catch(function(err) { alert('Reboot command sent.'); });
            }
        }
    </script>
</body>
</html>""")

    _SETTINGS_PAGE = _with_footer("""<!DOCTYPE html>
<html>
<head>
    <title>ESP32-CAM Settings (Async)</title>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: Arial, sans-serif; margin: 20px; background: #f4f4f9; }
        h1 { color: #333; }
        .card { background: #fff; padding: 20px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); margin-bottom: 20px; }
        h2 { color: #555; border-bottom: 2px solid #eee; padding-bottom: 10px; margin-top: 0; }
        label { display: block; margin-top: 15px; font-weight: bold; color: #333; }
        input, select { width: 100%; padding: 10px; margin-top: 5px; box-sizing: border-box; border: 1px solid #ccc; border-radius: 4px; font-size: 14px; }
        .row { display: flex; gap: 10px; } .col { flex: 1; }
        button { padding: 12px 20px; margin-top: 20px; cursor: pointer; border: none; border-radius: 4px; font-size: 16px; font-weight: bold; }
        .btn-save { background: #28a745; color: white; width: 100%; } .btn-save:hover { background: #218838; }
        .btn-cancel { background: #6c757d; color: white; } #status { margin-top: 15px; font-weight: bold; text-align: center; }
    </style>
</head>
<body>
    <h1>⚙️ Device Settings</h1>
    <div class="card"><h2>System & App Mode</h2>
        <label>Application Mode:</label>
        <select id="app_mode">
            <option value="streamer">Live Streamer (Sync)</option>
            <option value="streamer_async">Live Streamer (Async)</option>
            <option value="video">Video Recorder</option>
            <option value="doorbell">Smart Doorbell</option>
            <option value="motion">Motion Detection</option>
            <option value="tank_monitor">Tank Monitor</option>
            <option value="timelapse">Timelapse</option>
        </select>
    </div>
    <div class="card"><h2>WiFi Network</h2>
        <label>SSID:</label><input type="text" id="wifi_ssid">
        <label>Password:</label><input type="password" id="wifi_password">
    </div>
    <div class="card"><h2>Camera</h2>
        <div class="row"><div class="col"><label>Resolution:</label>
            <select id="cam_size"><option value="QQVGA">QQVGA</option><option value="QVGA">QVGA</option><option value="VGA">VGA</option><option value="SVGA">SVGA</option><option value="XGA">XGA</option><option value="HD">HD</option></select>
        </div><div class="col"><label>Quality (0-100):</label><input type="number" id="cam_quality" min="0" max="100"></div></div>
    </div>
    <div class="card"><h2>Notifications</h2>
        <label>Webhook URL:</label><input type="text" id="wh_url">
        <label>MQTT Broker:</label><input type="text" id="mqtt_broker">
        <div class="row"><div class="col"><label>MQTT Port:</label><input type="number" id="mqtt_port"></div>
        <div class="col"><label>MQTT Prefix:</label><input type="text" id="mqtt_prefix"></div></div>
    </div>
    <button class="btn-save" onclick="saveSettings()">💾 Save & Reboot</button>
    <button class="btn-cancel" onclick="location.href='/'">Cancel</button>
    <div id="status"></div>
    <script>
        fetch('/api/config').then(r => r.json()).then(d => {
            document.getElementById('app_mode').value = d.app ? d.app.mode : 'streamer';
            document.getElementById('wifi_ssid').value = (d.wifi && d.wifi.sta) ? d.wifi.sta.ssid : '';
            document.getElementById('wifi_password').value = (d.wifi && d.wifi.sta) ? d.wifi.sta.password : '';
            document.getElementById('cam_size').value = d.camera ? d.camera.frame_size : 'QVGA';
            document.getElementById('cam_quality').value = d.camera ? d.camera.quality : 50;
            document.getElementById('wh_url').value = d.webhook ? d.webhook.url : '';
            document.getElementById('mqtt_broker').value = d.mqtt ? d.mqtt.broker : '';
            document.getElementById('mqtt_port').value = d.mqtt ? d.mqtt.port : 1883;
            document.getElementById('mqtt_prefix').value = d.mqtt ? d.mqtt.topic_prefix : 'home/esp32cam';
        });
        function saveSettings() {
            var status = document.getElementById('status'); status.innerText = 'Saving...'; status.style.color = 'blue';
            // Send only the fields this form edits. The server deep-merges
            // them over the stored config, so enabled/disabled flags and
            // every other setting are preserved instead of being force-reset
            // (the old payload silently enabled webhook + MQTT and
            // randomized the MQTT client id on every save). An empty
            // password field keeps the stored password (handled server-side).
            var payload = {
                app: { mode: document.getElementById('app_mode').value },
                wifi: { mode: 'sta', sta: { ssid: document.getElementById('wifi_ssid').value, password: document.getElementById('wifi_password').value, hostname: 'esp32cam' } },
                camera: { frame_size: document.getElementById('cam_size').value, quality: parseInt(document.getElementById('cam_quality').value) },
                webhook: { url: document.getElementById('wh_url').value },
                mqtt: { broker: document.getElementById('mqtt_broker').value, port: parseInt(document.getElementById('mqtt_port').value), topic_prefix: document.getElementById('mqtt_prefix').value }
            };
            fetch('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) })
            .then(r => r.json()).then(d => {
                if (d.status === 'ok') { status.innerText = 'Saved! Rebooting device...'; status.style.color = 'green'; setTimeout(() => location.href='/', 3000); }
                else { status.innerText = 'Error: ' + d.message; status.style.color = 'red'; }
            }).catch(e => { status.innerText = 'Error saving: ' + e; status.style.color = 'red'; });
        }
    </script>
</body>
</html>""")

    _STREAM_PAGE = _with_footer("""<!DOCTYPE html>
<html>
<head>
    <title>ESP32-CAM Live Stream (Async)</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: sans-serif; background: #222; color: #fff; text-align: center; margin: 0; padding: 10px; }
        img { max-width: 100%; border: 2px solid #555; border-radius: 4px; }
        button { padding: 12px 24px; font-size: 16px; margin: 15px 5px; cursor: pointer; background: #007bff; color: white; border: none; border-radius: 4px; }
        button:hover { background: #0056b3; }
        button:disabled { background: #555; cursor: not-allowed; }
        #snap-status { min-height: 24px; font-size: 14px; color: #28a745; }
        #vid-status { min-height: 24px; font-size: 14px; color: #dc3545; font-weight: bold; margin-top: 10px; }
    </style>
</head>
<body>
    <h1>Live Stream</h1>
    <img src="/mjpeg" id="stream">
    <br>
    <button onclick="takeSnapshot()" id="snap-btn">Take Snapshot</button>
    <button onclick="toggleVideo()" id="vid-btn" style="background: #dc3545;">Start Video</button>
    <button onclick="location.href='/gallery'">Gallery</button>
    <button onclick="location.href='/'">Back to Control Panel</button>
    <div id="snap-status"></div>
    <div id="vid-status"></div>

    <script>
        function takeSnapshot() {
            var btn = document.getElementById('snap-btn');
            var stream = document.getElementById('stream');
            var status = document.getElementById('snap-status');
            btn.disabled = true; status.innerText = 'Saving...';
            var savedSrc = stream.src; stream.src = '';
            fetch('/api/snap').then(r => r.json()).then(d => {
                if (d.status === 'saved') { status.innerText = 'Saved to gallery'; }
                else { status.innerText = 'Failed: ' + (d.message || 'error'); status.style.color = '#dc3545'; }
            }).catch(e => { status.innerText = 'Error: ' + e; status.style.color = '#dc3545'; })
            .then(() => { stream.src = savedSrc; setTimeout(() => { status.innerText = ''; btn.disabled = false; }, 1500); });
        }

        let isRecording = false;
        function checkVideoStatus() {
            fetch('/api/video/status').then(r => r.json()).then(d => {
                const vidBtn = document.getElementById('vid-btn');
                const vidStatus = document.getElementById('vid-status');
                if (d.is_recording) {
                    isRecording = true;
                    vidBtn.innerText = 'Stop Video';
                    vidBtn.style.background = '#28a745';
                    vidStatus.innerText = '🔴 Recording: ' + d.filename;
                } else {
                    isRecording = false;
                    vidBtn.innerText = 'Start Video';
                    vidBtn.style.background = '#dc3545';
                }
            }).catch(e => console.log('Video status check failed:', e));
        }

        function toggleVideo() {
            const vidBtn = document.getElementById('vid-btn');
            const vidStatus = document.getElementById('vid-status');
            
            if (!isRecording) {
                vidBtn.innerText = 'Starting...';
                vidBtn.disabled = true;
                fetch('/api/video/start', { 
                    method: 'POST', 
                    headers: {'Content-Type': 'application/json'}, 
                    body: JSON.stringify({fps: 5, duration: 300}) 
                }).then(r => r.json()).then(d => {
                    vidBtn.disabled = false;
                    if (d.status === 'ok') {
                        checkVideoStatus();
                    } else {
                        vidStatus.innerText = 'Error: ' + d.message;
                    }
                });
            } else {
                vidBtn.innerText = 'Stopping...';
                vidBtn.disabled = true;
                fetch('/api/video/stop', { method: 'POST' })
                .then(r => r.json()).then(d => {
                    vidBtn.disabled = false;
                    if (d.status === 'ok') {
                        vidStatus.innerText = '✅ Saved: ' + d.file + ' (Check Gallery)';
                        vidStatus.style.color = '#28a745';
                        setTimeout(() => { vidStatus.innerText = ''; vidStatus.style.color = '#dc3545'; }, 5000);
                        checkVideoStatus();
                    } else {
                        vidStatus.innerText = 'Error: ' + d.message;
                    }
                });
            }
        }
        setInterval(checkVideoStatus, 2000);
        checkVideoStatus();
    </script>
</body>
</html>""")

    # -- gallery page -------------------------------------------------------
    # Static head (no %-formatting: CSS contains '%'). The summary line, the
    # cards, the player script and the tail are joined per request.
    _GALLERY_HEAD = """<!DOCTYPE html>
<html>
<head>
    <title>ESP32-CAM Gallery</title>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: Arial, sans-serif; margin: 12px; background: #f4f4f9; color: #333; }
        h1 { font-size: 22px; margin: 0 0 10px; }
        .card { background: #fff; padding: 12px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); margin-bottom: 12px; }
        a { color: #007bff; text-decoration: none; }
        button { padding: 5px 10px; margin: 2px; cursor: pointer; border: none; border-radius: 4px; font-size: 13px; background: #007bff; color: #fff; }
        button:hover { background: #0056b3; }
        button.danger { background: #dc3545; }
        #msg { margin-left: 8px; color: #28a745; font-weight: bold; }
        .note { font-size: 12px; color: #666; margin: 10px 0 0; }
        .warn { color: #dc3545; font-weight: bold; }
        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 10px; }
        .thumb { border: 1px solid #ddd; border-radius: 6px; padding: 6px; background: #fff; text-align: center; font-size: 12px; }
        .thumb img, .thumb .play { display: block; width: 100%; height: 110px; object-fit: cover; border-radius: 4px; background: #000; }
        .thumb .play { color: #fff; font-size: 30px; line-height: 110px; text-align: center; cursor: pointer; }
        .thumb .play:hover { background: #333; }
        .thumb p { margin: 6px 0 2px; word-break: break-all; }
        .meta { color: #666; font-size: 11px; margin-bottom: 4px; }
        body.list .grid { display: block; }
        body.list .thumb { margin-bottom: 6px; text-align: left; }
        body.list .thumb img, body.list .thumb .play { display: none; }
        #player { display: none; position: fixed; left: 0; top: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.93); z-index: 10; color: #fff; text-align: center; padding: 20px; box-sizing: border-box; }
        #player img { max-width: 96vw; max-height: 70vh; border: 2px solid #555; border-radius: 4px; background: #000; }
        #player button { font-size: 15px; padding: 8px 16px; }
        #player a { color: #9cf; }
        #p-status { min-height: 20px; color: #ffc107; }
    </style>
</head>
<body>
    <h1>ESP32-CAM Gallery</h1>
    <div class="card">
        <p><a href="/">&larr; Back to Control Panel</a> &nbsp; <a href="/stream">Live Stream</a> &nbsp;
        <button onclick="location.reload()">Refresh</button>
        <button onclick="document.body.classList.toggle('list')" title="Switch between thumbnails and a compact list">Thumbnails / List</button>
        <button class="danger" onclick="deleteAll()">Delete All</button>
        <span id="msg"></span></p>
"""
    _GALLERY_GRID_OPEN = """
    </div>
    <div class="card">
"""
    _GALLERY_GRID_CLOSE = """    </div>
    <p class="note">Click a thumbnail to open the full-size image. <strong>Play</strong> streams .avi / .mjpeg recordings right here (MJPEG decoded in the browser); <strong>Download</strong> saves the file for VLC. Thumbnails are the full-size JPEGs scaled by your browser, so they load lazily.</p>
"""

    # In-browser MJPEG player (no external libraries, works offline). See
    # esp32cam.avi.avi_frames() for the Python mirror of the AVI walk.
    _GALLERY_PLAYER_JS = """    <div id="player">
        <h2 id="p-title"></h2>
        <img id="p-img" alt="">
        <p><button id="p-toggle" onclick="togglePlay()">Pause</button>
        <span id="p-frame">0 / 0</span> &nbsp;
        <a id="p-dl" href="#">Download for VLC</a>
        <button onclick="closePlayer()">Close</button></p>
        <p id="p-status"></p>
    </div>
    <script id="mjpeg-player">
        // Minimal MJPEG player: fetch the file, split it into JPEG frames and
        // show them at the AVI header frame rate (5 fps for raw .mjpeg).
        var P = { frames: [], i: 0, ms: 200, timer: null, url: null };
        function u32(b, o) { return b[o] | (b[o + 1] << 8) | (b[o + 2] << 16) | (b[o + 3] << 24); }
        function tag(b, o) { return String.fromCharCode(b[o], b[o + 1], b[o + 2], b[o + 3]); }

        // Walk the RIFF chunks: avih (nested in LIST hdrl) carries
        // dwMicroSecPerFrame, LIST movi holds the frame chunks ('00dc').
        // Malformed data throws; the caller falls back to a marker scan.
        function aviFrames(b) {
            var frames = [], usec = 0, p = 12, n, id, q, end, movi = -1;
            if (b.length < 12 || tag(b, 0) !== 'RIFF' || tag(b, 8) !== 'AVI ') { throw new Error('not an AVI file'); }
            while (p + 8 <= b.length) {
                id = tag(b, p); n = u32(b, p + 4);
                if (n === 0) { break; }
                if (id === 'LIST' && tag(b, p + 8) === 'hdrl') {
                    q = p + 12; end = Math.min(b.length, p + 8 + n);
                    while (q + 8 <= end) {
                        if (tag(b, q) === 'avih') { usec = u32(b, q + 8); break; }
                        q += 8 + u32(b, q + 4) + (u32(b, q + 4) & 1);
                    }
                } else if (id === 'LIST' && tag(b, p + 8) === 'movi') {
                    movi = p + 12;
                    break;
                }
                p += 8 + n + (n & 1);             // chunks are word-aligned
            }
            if (movi < 0) { throw new Error('no movi chunk'); }
            for (p = movi; p + 8 <= b.length; p += 8 + n + (n & 1)) {
                id = tag(b, p); n = u32(b, p + 4);
                if (id === 'idx1') { break; }
                if (id === '00dc' || id === '00db') { frames.push(b.subarray(p + 8, p + 8 + n)); }
                if (n === 0) { break; }
            }
            if (!frames.length) { throw new Error('no video chunks'); }
            return { frames: frames, usec: usec };
        }

        // Raw MJPEG (or a damaged AVI): split on JPEG SOI/EOI markers.
        function splitMjpeg(b) {
            var frames = [], start = -1, i;
            for (i = 0; i + 1 < b.length; i++) {
                if (b[i] !== 0xFF) { continue; }
                if (b[i + 1] === 0xD8) { start = i; }
                else if (b[i + 1] === 0xD9 && start >= 0) { frames.push(b.subarray(start, i + 2)); start = -1; i++; }
            }
            return frames;
        }

        function setStatus(s) { document.getElementById('p-status').innerText = s || ''; }
        function stopPlay() { if (P.timer) { clearInterval(P.timer); P.timer = null; } }
        function dropUrl() { if (P.url) { URL.revokeObjectURL(P.url); P.url = null; } }
        function showFrame() {
            var fr = P.frames[P.i];
            if (!fr) { return; }
            dropUrl();
            P.url = URL.createObjectURL(new Blob([fr], { type: 'image/jpeg' }));
            document.getElementById('p-img').src = P.url;
            document.getElementById('p-frame').innerText = (P.i + 1) + ' / ' + P.frames.length;
        }
        function step() { P.i = (P.i + 1) % P.frames.length; showFrame(); }
        function setPlaying(on) {
            stopPlay();
            document.getElementById('p-toggle').innerText = on ? 'Pause' : 'Play';
            if (on) { step(); P.timer = setInterval(step, P.ms); }
        }
        function togglePlay() { setPlaying(!P.timer); }
        function closePlayer() { stopPlay(); dropUrl(); P.frames = []; document.getElementById('player').style.display = 'none'; }

        function openPlayer(name) {
            stopPlay(); dropUrl(); P.frames = []; P.i = 0;
            document.getElementById('player').style.display = 'block';
            document.getElementById('p-title').innerText = name;
            document.getElementById('p-dl').href = '/gallery/download?name=' + encodeURIComponent(name);
            document.getElementById('p-img').removeAttribute('src');
            document.getElementById('p-toggle').innerText = 'Play';
            document.getElementById('p-frame').innerText = '0 / 0';
            setStatus('Loading ' + name + ' ...');
            fetch('/gallery/' + encodeURIComponent(name)).then(function (r) {
                if (!r.ok) { throw new Error('HTTP ' + r.status); }
                return r.arrayBuffer();
            }).then(function (buf) {
                var b = new Uint8Array(buf), info = null;
                if (name.toLowerCase().slice(-4) === '.avi') {
                    try { info = aviFrames(b); } catch (e) { setStatus(e.message + ' - scanning for JPEG markers'); }
                }
                P.frames = (info && info.frames.length) ? info.frames : splitMjpeg(b);
                if (!P.frames.length) { throw new Error('no JPEG frames found'); }
                var usec = (info && info.usec > 0) ? info.usec : 200000;   // raw .mjpeg: 5 fps
                P.ms = Math.max(20, Math.min(2000, usec / 1000));
                P.i = 0; showFrame(); setPlaying(true);
                setStatus(P.frames.length + ' frames @ ' + (1000 / P.ms).toFixed(1) + ' fps');
            }).catch(function (e) {
                setStatus('Cannot play ' + name + ': ' + (e && e.message ? e.message : e));
            });
        }

        function del(name) {
            if (!confirm('Delete ' + name + '?')) return;
            fetch('/api/gallery/delete', { method: 'POST', headers: {'Content-Type': 'application/json'},
                                           body: JSON.stringify({name: name}) })
                .then(r => r.json()).then(d => { if (d.status !== 'ok') alert('Error: ' + (d.message || 'delete failed')); location.reload(); })
                .catch(e => alert('Error: ' + e));
        }
        function deleteAll() {
            if (!confirm('Delete ALL files in the gallery?')) return;
            fetch('/api/delete?all=1', { method: 'POST' }).then(() => location.reload());
        }
    </script>
</body>
</html>"""

    # ------------------------------------------------------------------
    async def start(self, port=80):
        if self._running:
            log.warning("Server already running")
            return
        self._port = port
        self._server = await asyncio.start_server(self._handle_client, '0.0.0.0', port)
        self._running = True
        gc.collect()                      # once at startup, never per request
        log.info("Async HTTP server started on port %d", port)

    async def serve_forever(self):
        log.info("Serving requests asynchronously...")
        # Idle-time garbage collection replaces the gc.collect() calls that
        # used to run inside snapshot/upload handlers and on every frame.
        last_gc = _ticks_ms()
        while self._running:
            await asyncio.sleep(_SERVE_TICK_S)
            interval = self._gc_interval()
            if interval > 0 and _ticks_diff(_ticks_ms(), last_gc) >= interval * 1000:
                gc.collect()
                last_gc = _ticks_ms()

    def _gc_interval(self):
        """Seconds between idle-time collections (httpd.gc_interval_s, 0 = off)."""
        try:
            if self.config:
                return float(self.config.get("httpd.gc_interval_s", 30) or 0)
        except (TypeError, ValueError):
            pass
        return 30.0

    def stop(self):
        self._running = False
        if self._server:
            try:
                self._server.close()
            except Exception as e:
                log.error("Failed to close server: %s", e)
            self._server = None
        log.info("Async HTTP server stopped")

    async def _client_watchdog(self, writer, done):
        """Close the socket of a client that does not finish sending its
        request within _REQ_TIMEOUT_S seconds (idle browser pre-connects,
        broken devices): lwIP has few sockets and each one held is one
        another client cannot get. Disarmed by ``done[0] = True`` once the
        request has been read, so streams and slow downloads are never cut."""
        try:
            for _ in range(int(_REQ_TIMEOUT_S)):
                if done[0]:
                    return
                await asyncio.sleep(1)
            if not done[0]:
                log.warning("Client sent no complete request within %ds; closing", _REQ_TIMEOUT_S)
                writer.close()
        except Exception as e:
            log.debug("watchdog: %s", e)

    async def _handle_client(self, reader, writer):
        # asyncio.start_server runs this coroutine as its own task per
        # connection, so a slow client only stalls itself.
        done = [False]
        asyncio.create_task(self._client_watchdog(writer, done))
        try:
            request_line = await reader.readline()
            if not request_line:
                return
            try:
                request_str = request_line.decode('utf-8').strip()
            except:
                request_str = request_line.decode('latin-1').strip()
            parts = request_str.split(' ')
            if len(parts) < 2:
                return
            method = parts[0]
            path = parts[1]
            log.debug("%s %s", method, path)

            headers = {}
            content_length = 0
            n_headers = 0
            while True:
                line = await reader.readline()
                if not line or line == b'\r\n' or line == b'\n':
                    break
                n_headers += 1
                if n_headers > _MAX_HEADERS:
                    await self._send_response(writer, 431, "Too many header lines")
                    return
                try:
                    line_str = line.decode('utf-8').strip()
                except:
                    line_str = line.decode('latin-1').strip()
                if ':' in line_str:
                    key, value = line_str.split(':', 1)
                    headers[key.strip().lower()] = value.strip()
                    if key.strip().lower() == 'content-length':
                        content_length = int(value.strip())

            # Never allocate an unbounded body (a Content-Length of 100 MB
            # used to be read into RAM before the upload handler said no).
            if content_length > _MAX_BODY:
                await self._send_response(writer, 413,
                                          "Body too large (limit %d bytes)" % _MAX_BODY)
                return

            body = b''
            if content_length > 0:
                try:
                    body = await reader.readexactly(content_length)
                except Exception:
                    body = await reader.read(content_length)
            done[0] = True                      # request received: disarm watchdog

            if method == 'GET':
                await self._handle_get(writer, path)
            elif method == 'POST':
                await self._handle_post(writer, path, headers, body)
            else:
                await self._send_response(writer, 405, "Method Not Allowed")
        except Exception as e:
            log.debug("Client handler error: %s", e)
        finally:
            done[0] = True
            try:
                writer.close()
                await writer.wait_closed()
            except:
                pass

    async def _handle_get(self, writer, path):
        if path == '/':
            await self._serve_status_page(writer)
        elif path == '/settings':
            await self._serve_settings_page(writer)
        elif path == '/stream':
            await self._serve_stream_page(writer)
        elif path == '/mjpeg':
            await self._serve_mjpeg_stream(writer)
        elif path == '/capture':
            await self._serve_snapshot(writer)
        elif path == '/api/snap':
            await self._handle_api_snap(writer)
        elif path == '/api/status':
            await self._serve_api_status(writer)
        elif path == '/api/config':
            await self._serve_api_config(writer)
        elif path == '/api/battery':
            await self._serve_api_battery(writer)
        elif path == '/api/diagnostics':
            await self._serve_api_diagnostics(writer)
        elif path == '/api/video/status':
            await self._serve_api_video_status(writer)
        elif path == '/api/gallery' or path.startswith('/api/gallery?'):
            await self._serve_api_gallery(writer, path)
        elif path == '/gallery' or path.startswith('/gallery?'):
            await self._serve_gallery_index(writer, path)
        elif path.startswith('/gallery/download'):
            query = self._query(path)
            await self._serve_gallery_file(writer, query.get('name', ''),
                                         download=True)
        elif path.startswith('/gallery/'):
            filename = self._urldecode(path.split('/gallery/', 1)[1])
            await self._serve_gallery_file(writer, filename, download=False)
        elif path.startswith('/api/delete'):
            # Deleting is POST-only (the gallery buttons use fetch POST);
            # a GET link that destroys files was an accident waiting to
            # happen (web crawler / prefetch).
            await self._send_response(writer, 405, "Use POST (gallery buttons)")
        else:
            await self._send_response(writer, 404, "Not Found")

    async def _handle_post(self, writer, path, headers, body):
        # JSON endpoints get a decoded string; /api/upload keeps the raw
        # bytes (binary-safe) and skips the decode of up to 64 KB entirely.
        if path == '/api/upload':
            await self._handle_api_upload(writer, headers, body)
            return
        if isinstance(body, (bytes, memoryview)):
            body_str = bytes(body).decode('utf-8', 'replace')
        else:
            body_str = body
        if path == '/api/led':
            await self._handle_api_led(writer, body_str)
        elif path == '/api/config':
            await self._handle_api_config_update(writer, body_str)
        elif path == '/api/settings':
            await self._handle_api_settings_save(writer, body_str)
        elif path == '/api/reboot':
            await self._handle_api_reboot(writer)
        elif path == '/api/video/start':
            await self._handle_api_video_start(writer, body_str)
        elif path == '/api/video/stop':
            await self._handle_api_video_stop(writer)
        elif path.startswith('/api/gallery/delete'):
            await self._handle_api_gallery_delete(writer, body_str)
        elif path.startswith('/api/delete'):
            await self._handle_api_delete(writer, path)
        else:
            await self._send_response(writer, 404, "Not Found")

    async def _serve_status_page(self, writer):
        await self._send_html(writer, self._STATUS_PAGE)

    async def _serve_settings_page(self, writer):
        await self._send_html(writer, self._SETTINGS_PAGE)

    async def _serve_stream_page(self, writer):
        await self._send_html(writer, self._STREAM_PAGE)

    def _stream_interval(self):
        """Frame interval for the MJPEG stream: 1 / stream.fps (default 15,
        clamped to 1..30). Fewer captures per second leaves the loop free for
        the other clients."""
        fps = 15
        if self.config:
            try:
                fps = int(self.config.get("stream.fps", 15) or 15)
            except (TypeError, ValueError):
                fps = 15
        return 1.0 / max(1, min(30, fps))

    async def _serve_mjpeg_stream(self, writer):
        if not self.camera or not self.camera.is_initialized():
            await self._send_response(writer, 503, "Camera not available")
            return
        if self.frame_hub is None:
            await self._send_response(writer, 503, "Camera not available")
            return
        if self.led and hasattr(self.led, 'should_flash_on_capture') and self.led.should_flash_on_capture():
            self.led.flash(100)             # one-time, opt-in (led.flash_on_capture)
        boundary = "frame"
        header = "HTTP/1.0 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=%s\r\nCache-Control: no-cache\r\nPragma: no-cache\r\n\r\n" % boundary
        try:
            writer.write(header.encode('utf-8'))
            await writer.drain()
        except Exception as e:
            log.error("Failed to send MJPEG header: %s", e)
            return
        # Frames come from the shared FrameHub (one capture per tick for
        # every client and the recorder), never from camera.capture() here.
        sub = self.frame_hub.subscribe(interval=self._stream_interval())
        try:
            while self._running:
                # Portable wait (no wait_for/ThreadSafeFlag cancellation);
                # None means the hub stalled: keep the connection open.
                jpeg = await sub.get(2.0)
                if not jpeg:
                    continue
                frame_header = "--%s\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % (boundary, len(jpeg))
                # ONE write per frame (header + JPEG + CRLF concatenated):
                # three writes meant up to three TCP segments and extra
                # drain() round trips per frame.
                writer.write(b"".join((frame_header.encode('utf-8'), jpeg, b"\r\n")))
                await writer.drain()
                del jpeg
        except Exception as e:
            log.debug("Stream client disconnected: %s", e)
        finally:
            self.frame_hub.unsubscribe(sub)

    async def _grab_frame(self, timeout=2.0):
        """One JPEG for the snapshot endpoints. While the stream/recorder is
        running the next hub frame is used instead of a second, concurrent
        sensor capture; otherwise the camera is captured directly."""
        hub = self.frame_hub
        if hub is not None and hub.is_running():
            sub = hub.subscribe()
            try:
                jpeg = await sub.get(timeout)
            finally:
                hub.unsubscribe(sub)
            if jpeg:
                return jpeg
        return await self.camera.capture()

    async def _save_snapshot(self, jpeg, prefix="snapshot"):
        """Save a still to the gallery. The file is written in _SNAPSHOT_CHUNK
        pieces with a yield to the event loop between them, so a running
        stream stalls for one chunk (~8 KB, a few ms) instead of the whole
        SD write. open()/close() still update the FAT in one short blocking
        call each -- unavoidable without threads. Returns the file name."""
        if not self.config or not self.config.get("sd.enabled", True):
            return None
        try:
            sd = self._gallery_sd()
            if sd is None:
                return None
            filename, filepath = sd.image_path(prefix)
            with open(filepath, "wb") as f:
                view = memoryview(jpeg)
                for i in range(0, len(view), _SNAPSHOT_CHUNK):
                    f.write(view[i:i + _SNAPSHOT_CHUNK])
                    await asyncio.sleep(0)        # let stream clients send
            log.info("Saved %s (%d bytes)", filename, len(view))
            self._gallery_cache = None            # new file: rescan next time
            return filename
        except Exception as e:
            log.error("Failed to save snapshot to SD: %s", e)
            return None

    async def _serve_snapshot(self, writer):
        if not self.camera or not self.camera.is_initialized():
            await self._send_response(writer, 503, "Camera not available")
            return
        jpeg = await self._grab_frame()
        if jpeg is None:
            await self._send_response(writer, 500, "Capture failed")
            return
        try:
            response = "HTTP/1.0 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\nCache-Control: no-cache\r\n\r\n" % len(jpeg)
            writer.write(response.encode('utf-8') + bytes(jpeg))
            await writer.drain()
        except Exception as e:
            log.error("Failed to send snapshot: %s", e)
        # The client already has the picture; the SD copy goes out in chunks.
        await self._save_snapshot(jpeg, "snapshot")
        del jpeg

    async def _handle_api_snap(self, writer):
        if not self.camera or not self.camera.is_initialized():
            await self._send_json(writer, {"status": "error", "message": "camera not available"})
            return
        jpeg = await self._grab_frame()
        if jpeg is None:
            await self._send_json(writer, {"status": "error", "message": "capture failed"})
            return
        saved_path = await self._save_snapshot(jpeg, "snapshot")
        del jpeg
        if saved_path:
            await self._send_json(writer, {"status": "saved", "file": saved_path})
        else:
            await self._send_json(writer, {"status": "error", "message": "SD save failed"})

    async def _serve_api_status(self, writer):
        await self._send_json(writer, {
            "server": "async",
            "version": VERSION,
            "build": BUILD_DATE,
            "camera_initialized": self.camera.is_initialized() if self.camera else False,
            "led_available": self.led.is_available() if self.led else False,
            "led_on": self.led.is_on() if self.led else False,
            "frame_hub": self.frame_hub.subscriber_count() if self.frame_hub else 0,
        })

    async def _serve_api_config(self, writer):
        if not self.config:
            await self._send_response(writer, 503, "Config not available")
            return
        data = self.config.as_dict()
        if not self.config.get("httpd.expose_secrets", False):
            self._strip_secrets(data)
        await self._send_json(writer, data)

    @staticmethod
    def _strip_secrets(data):
        """Blank out passwords unless httpd.expose_secrets is true."""
        try:
            if isinstance(data.get("wifi"), dict):
                if isinstance(data["wifi"].get("sta"), dict):
                    data["wifi"]["sta"]["password"] = ""
                if isinstance(data["wifi"].get("ap"), dict):
                    data["wifi"]["ap"]["password"] = ""
            if isinstance(data.get("mqtt"), dict):
                data["mqtt"]["password"] = ""
        except (KeyError, TypeError, AttributeError):
            pass
        return data

    async def _serve_api_battery(self, writer):
        if self.battery:
            await self._send_json(writer, self.battery.get_status())
        else:
            await self._send_json(writer, {"enabled": False, "voltage": None, "percentage": None, "low": False})

    async def _serve_api_diagnostics(self, writer):
        if self.diagnostics:
            await self._send_json(writer, self.diagnostics.get_all())
        else:
            await self._send_json(writer, {
                "server": "async",
                "uptime_seconds": 0, "uptime_str": "N/A",
                "ram": {"free_kb": gc.mem_free() // 1024, "percent_used": 0},
                "sd": {"mounted": False, "free_str": "N/A"},
                "wifi": {"connected": False, "rssi_str": "N/A", "ip": "N/A"}
            })

    async def _serve_api_video_status(self, writer):
        if self.video_recorder:
            await self._send_json(writer, self.video_recorder.get_status())
        else:
            await self._send_json(writer, {"is_recording": False, "filename": None, "fps": 0})

    async def _handle_api_video_start(self, writer, body):
        if not self.video_recorder:
            await self._send_json(writer, {"status": "error", "message": "Video recorder not available"})
            return
        try:
            data = json.loads(body)
            fps = int(data.get("fps", 5))
            duration = int(data.get("duration", 300))
            fps = max(1, min(10, fps))
            duration = max(5, min(300, duration))
            result = await self.video_recorder.start(fps=fps, duration=duration)
            await self._send_json(writer, result)
        except Exception as e:
            log.error("Video start error: %s", e)
            await self._send_json(writer, {"status": "error", "message": str(e)})

    async def _handle_api_video_stop(self, writer):
        if not self.video_recorder:
            await self._send_json(writer, {"status": "error", "message": "Video recorder not available"})
            return
        try:
            result = await self.video_recorder.stop()
            self._gallery_cache = None            # new recording in the gallery
            await self._send_json(writer, result)
        except Exception as e:
            log.error("Video stop error: %s", e)
            await self._send_json(writer, {"status": "error", "message": str(e)})

    # -- gallery ------------------------------------------------------------
    @staticmethod
    def _urldecode(v):
        """Minimal percent-decoding ('+' -> space, %XX -> char)."""
        if '%' not in v and '+' not in v:
            return v
        v = v.replace('+', ' ')
        res = ''
        i = 0
        try:
            while i < len(v):
                if v[i] == '%' and i + 2 < len(v):
                    res += chr(int(v[i + 1:i + 3], 16))
                    i += 3
                else:
                    res += v[i]
                    i += 1
        except ValueError:
            return v
        return res

    @classmethod
    def _query(cls, path):
        """Parse '?a=1&b=2' into a dict (minimal percent-decoding)."""
        out = {}
        if '?' not in path:
            return out
        for part in path.split('?', 1)[1].split('&'):
            if not part:
                continue
            if '=' in part:
                k, v = part.split('=', 1)
            else:
                k, v = part, ''
            out[k] = cls._urldecode(v)
        return out

    @staticmethod
    def _safe_gallery_name(name):
        """Return the name if it is a plain file name inside the gallery dir,
        else None. Rejects path separators, '..' and NUL."""
        if not name or not isinstance(name, str):
            return None
        if len(name) > 128 or name.startswith('.'):
            return None
        if '/' in name or '\\' in name or '..' in name or '\x00' in name:
            return None
        return name

    _URL_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")

    @classmethod
    def _urlquote(cls, s):
        """Percent-encode everything outside the URL-safe set (names from
        user-uploaded files may contain spaces, '&', '#' ...)."""
        out = []
        for ch in s:
            if ch in cls._URL_SAFE:
                out.append(ch)
            else:
                for b in ch.encode('utf-8'):
                    out.append('%%%02X' % b)
        return "".join(out)

    @staticmethod
    def _esc(s):
        """HTML-escape text for elements and double/single-quoted attributes."""
        return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace('"', "&quot;").replace("'", "&#39;"))

    @staticmethod
    def _js_str(s):
        """A JS string literal (json.dumps) that is safe inside an HTML
        attribute: quotes become entities, the browser decodes them before
        the handler runs."""
        return AsyncHTTPServer._esc(json.dumps(s))

    def _gallery_dir(self):
        if self.video_recorder is not None and getattr(self.video_recorder, "gallery_dir", None):
            return self.video_recorder.gallery_dir
        if self.config:
            return self.config.get("sd.gallery_dir", "/sd/captures")
        return "/sd/captures"

    def _gallery_sd(self):
        """Mounted SDManager for the gallery dir, or None when unavailable.
        The instance is kept: is_mounted() is a flag check, so serving 60
        thumbnails no longer lists the mount point 60 times."""
        sd = self._sd
        if sd is not None and sd.is_mounted():
            return sd
        try:
            from .sd import SDManager
            mount_point = self.config.get("sd.mount_point", "/sd") if self.config else "/sd"
            sd = SDManager(mount_point=mount_point, gallery_dir=self._gallery_dir())
            if sd.mount():
                self._sd = sd
                return sd
        except Exception as e:
            log.error("SD mount for gallery failed: %s", e)
        return None

    @staticmethod
    def _content_type(name, download=False):
        lower = name.lower()
        if lower.endswith(".avi"):
            return "video/x-msvideo"
        if lower.endswith((".jpg", ".jpeg")):
            return "image/jpeg"
        if lower.endswith(".mjpeg") and not download:
            return "video/x-motion-jpeg"
        return "application/octet-stream"

    @staticmethod
    def _fmt_size(size):
        try:
            size = int(size)
        except (TypeError, ValueError):
            return "-"
        if size >= 1024 * 1024:
            return "%.1f MB" % (size / (1024.0 * 1024.0))
        if size >= 1024:
            return "%.1f KB" % (size / 1024.0)
        return "%d B" % size

    @staticmethod
    def _fmt_time(mtime):
        try:
            t = time.localtime(mtime)
            return "%04d-%02d-%02d %02d:%02d:%02d" % (t[0], t[1], t[2], t[3], t[4], t[5])
        except Exception:
            return "-"

    @staticmethod
    def _epoch_from_ymd(year, month, day, hour, minute, second):
        """Epoch of a wall-clock date as if it were UTC -- integer-only
        arithmetic (Howard Hinnant's civil-from-days), no time.mktime(): its
        tuple rules differ between CPython and MicroPython builds."""
        days = _days_from_civil(year, month, day)
        return ((days * 24 + hour) * 60 + minute) * 60 + second

    @classmethod
    def _time_from_name(cls, name):
        """Creation time encoded in the suite's <prefix>_YYYYMMDD-HHMMSS.ext
        file names: ``(epoch, "YYYY-MM-DD HH:MM:SS")``, or None for foreign
        names. Reading it from the name saves an os.stat() per file -- 60
        files per gallery view. The epoch treats the wall clock as UTC, so
        it sorts consistently and the string shows exactly the stamp the
        file was created with (what the user expects)."""
        base = name.rsplit(".", 1)[0]
        i = base.rfind("_")
        if i < 0 or len(base) - i - 1 != 15:
            return None
        ts = base[i + 1:]
        if ts[8] != "-" or not (ts[:8].isdigit() and ts[9:].isdigit()):
            return None
        year, month, day = int(ts[0:4]), int(ts[4:6]), int(ts[6:8])
        hour, minute, second = int(ts[9:11]), int(ts[11:13]), int(ts[13:15])
        if not (1 <= month <= 12 and 1 <= day <= 31 and hour < 24
                and minute < 60 and second < 60):
            return None
        text = "%04d-%02d-%02d %02d:%02d:%02d" % (year, month, day, hour, minute, second)
        return cls._epoch_from_ymd(year, month, day, hour, minute, second), text

    def _scan_gallery(self):
        """All media files in the gallery as [(name, size, mtime, time_str)],
        newest first, or None when the SD card is unavailable. No os.stat()
        for files the suite created on firmware whose ilistdir carries the
        size."""
        sd = self._gallery_sd()
        if sd is None:
            return None
        files = []
        try:
            for entry in _ilistdir(sd.gallery_dir):
                if _entry_is_dir(entry):
                    continue
                name, size = _entry_name_size(entry, sd.gallery_dir)
                if not name or name.startswith(".") or \
                        not name.lower().endswith(_GALLERY_EXTS):
                    continue
                info = self._time_from_name(name)
                mtime, tstr = info if info else (None, None)
                if mtime is None or size is None:
                    # foreign file name, or a port whose ilistdir has no size
                    try:
                        st = os.stat(sd.gallery_dir + "/" + name)
                    except OSError:
                        continue
                    if mtime is None:
                        mtime = st[8]
                        tstr = self._fmt_time(mtime)
                    if size is None:
                        size = st[6]
                files.append((name, size, mtime, tstr))
        except OSError as e:
            log.error("Failed to list gallery: %s", e)
            return []
        files.sort(key=lambda f: f[2], reverse=True)
        return files

    def _gallery_files(self, fresh=False):
        """Full newest-first listing, cached for _GALLERY_CACHE_S seconds
        (None = SD unavailable). ``fresh`` forces a rescan."""
        now = _ticks_ms()
        cache = self._gallery_cache
        if not fresh and cache is not None and \
                _ticks_diff(now, cache[0]) < _GALLERY_CACHE_MS:
            return cache[1]
        files = self._scan_gallery()
        if files is None:
            return None
        self._gallery_cache = (now, files)
        return files

    @staticmethod
    def _limit_from(query, default=_GALLERY_DEFAULT_LIMIT):
        """?limit=N clamped to 1.._GALLERY_MAX_LIMIT (bad values -> default)."""
        try:
            limit = int(query.get("limit", default))
        except (TypeError, ValueError):
            limit = default
        return max(1, min(_GALLERY_MAX_LIMIT, limit))

    async def _serve_api_gallery(self, writer, path):
        query = self._query(path)
        limit = self._limit_from(query)
        files = self._gallery_files()
        if files is None:
            await self._send_json(writer, {"status": "error",
                                           "message": "SD card not available", "files": []})
            return
        shown = files[:limit]
        await self._send_json(writer, {
            "dir": self._gallery_dir(),
            "count": len(shown),
            "total": len(files),
            "limit": limit,
            "files": [{"name": n, "size": s, "mtime": m, "time": t}
                      for n, s, m, t in shown],
        })

    def _gallery_card(self, name, size, time_str):
        """One gallery tile: thumbnail (or a Play tile for videos), name,
        size, date, download and delete."""
        quoted = self._urlquote(name)
        text = self._esc(name)
        js = self._js_str(name)
        meta = '<div class="meta">%s &middot; %s</div>' % (self._fmt_size(size),
                                                           time_str or "-")
        buttons = ('<a href="/gallery/download?name=%s"><button>Download</button></a>'
                   '<button class="danger" onclick="del(%s)">Delete</button>'
                   % (quoted, js))
        if name.lower().endswith((".jpg", ".jpeg")):
            media = ('<a href="/gallery/download?name=%s" target="_blank" title="Open full size">'
                     '<img src="/gallery/%s" loading="lazy" alt="%s"></a>'
                     % (quoted, quoted, text))
            caption = text
        else:
            # .avi / .mjpeg: browsers cannot play MJPEG natively -> in-page player
            media = ('<div class="play" onclick="openPlayer(%s)" title="Play in browser">'
                     '&#9654;</div>' % js)
            caption = '&#127909; ' + text
            buttons = '<button onclick="openPlayer(%s)">Play</button>' % js + buttons
        return '<div class="thumb">%s<p>%s</p>%s%s</div>\n' % (media, caption, meta, buttons)

    def _gallery_html(self, files, limit=_GALLERY_DEFAULT_LIMIT):
        """The gallery page: static head/tail plus the file cards (the only
        part that changes per request)."""
        if files is None:
            summary = '        <p class="warn">SD card not available.</p>\n'
            cards = ''
        elif not files:
            summary = '        <p>No files saved yet.</p>\n'
            cards = ''
        else:
            total = len(files)
            shown = min(total, limit)
            summary = '        <p class="note">Showing %d of %d files, newest first.' % (shown, total)
            if shown < total:
                more = min(_GALLERY_MAX_LIMIT, max(2 * limit, _GALLERY_DEFAULT_LIMIT))
                summary += ' <a href="/gallery?limit=%d">Show more</a>' % more
            summary += '</p>\n'
            cards = "".join([self._gallery_card(n, s, t) for n, s, _m, t in files[:shown]])
        return "".join((self._GALLERY_HEAD, summary, self._GALLERY_GRID_OPEN, cards,
                        self._GALLERY_GRID_CLOSE, self._GALLERY_PLAYER_JS))

    async def _serve_gallery_index(self, writer, path="/gallery"):
        limit = self._limit_from(self._query(path))
        files = self._gallery_files()
        await self._send_html(writer, self._gallery_html(files, limit))

    async def _serve_gallery_file(self, writer, filename, download=True):
        """Stream one gallery file (download=attachment, else inline)."""
        name = self._safe_gallery_name(filename)
        if not name:
            await self._send_response(writer, 400, "Bad filename")
            return
        sd = self._gallery_sd()
        if sd is None:
            await self._send_response(writer, 503, "SD card not available")
            return
        filepath = sd.gallery_dir + "/" + name
        try:
            st = os.stat(filepath)
            size = st[6]
        except OSError:
            await self._send_response(writer, 404, "File not found")
            return
        if (st[0] & 0xF000) != 0x8000:
            await self._send_response(writer, 404, "Not a file")
            return
        content_type = self._content_type(name, download)
        if download:
            disposition = 'attachment; filename="%s"' % name.replace('"', '').replace('\r', '')
            cache = "no-cache"
        else:
            disposition = "inline"
            # Thumbnails and player fetches repeat on every gallery reload;
            # files in the gallery never change once written.
            cache = "max-age=1800"
        response = ("HTTP/1.0 200 OK\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
                    "Content-Disposition: %s\r\nCache-Control: %s\r\n\r\n"
                    % (content_type, size, disposition, cache))
        try:
            writer.write(response.encode('utf-8'))
            await writer.drain()
            with open(filepath, "rb") as f:
                while True:
                    chunk = f.read(4096)
                    if not chunk:
                        break
                    writer.write(chunk)
                    await writer.drain()
        except Exception as e:
            log.debug("Gallery transfer of %s ended: %s", name, e)

    def _delete_gallery_file(self, name):
        """Remove one gallery file and its .txt sidecar. Returns True if the
        media file existed."""
        sd = self._gallery_sd()
        if sd is None:
            return None
        filepath = sd.gallery_dir + "/" + name
        try:
            os.stat(filepath)
        except OSError:
            return False
        try:
            os.remove(filepath)
        except OSError:
            return False
        try:
            os.remove(sd.gallery_dir + "/" + name.rsplit(".", 1)[0] + ".txt")
        except OSError:
            pass
        self._gallery_cache = None                # gone now, not in 3 s
        return True

    async def _handle_api_gallery_delete(self, writer, body):
        try:
            data = json.loads(body) if body else {}
            name = self._safe_gallery_name(data.get("name"))
        except (ValueError, AttributeError):
            name = None
        if not name:
            await self._send_json(writer, {"status": "error", "message": "Invalid file name"})
            return
        try:
            deleted = self._delete_gallery_file(name)
        except Exception as e:
            log.error("Gallery delete failed: %s", e)
            await self._send_json(writer, {"status": "error", "message": str(e)})
            return
        if deleted is None:
            await self._send_json(writer, {"status": "error", "message": "SD card not available"})
        elif deleted:
            log.info("Deleted gallery file %s", name)
            await self._send_json(writer, {"status": "ok", "deleted": name})
        else:
            await self._send_json(writer, {"status": "error", "message": "File not found"})

    async def _handle_api_delete(self, writer, path):
        """Legacy endpoint: POST /api/delete?file=NAME or ?all=1 (HTML reply)."""
        filename = None
        delete_all = False
        if '?' in path:
            query = self._query(path)
            filename = query.get('file')
            delete_all = query.get('all') == '1'
        try:
            if delete_all:
                files = self._gallery_files(fresh=True)
                if files is None:
                    await self._send_response(writer, 503, "SD card not available")
                    return
                count = 0
                for name, _size, _mtime, _t in files:
                    if self._delete_gallery_file(name):
                        count += 1
                html = "<html><body><h1>Success</h1><p>Deleted %d files.</p><p><a href='/gallery'>Back to Gallery</a></p></body></html>" % count
                await self._send_html(writer, html)
            elif filename:
                deleted = self._delete_gallery_file(self._safe_gallery_name(filename) or "")
                if deleted is None:
                    await self._send_response(writer, 503, "SD card not available")
                elif deleted:
                    html = "<html><body><h1>Success</h1><p>Deleted %s</p><p><a href='/gallery'>Back to Gallery</a></p></body></html>" % self._esc(filename)
                    await self._send_html(writer, html)
                else:
                    await self._send_response(writer, 404, "File not found")
            else:
                await self._send_response(writer, 400, "No file specified")
        except Exception as e:
            await self._send_response(writer, 500, "Error: %s" % e)

    async def _handle_api_led(self, writer, body):
        if not self.led:
            await self._send_response(writer, 503, "LED not available")
            return
        try:
            data = json.loads(body)
            action = data.get('action', '')
            if action == 'on': self.led.on()
            elif action == 'off': self.led.off()
            elif action == 'flash': self.led.flash(100)
            elif action == 'blink': self.led.blink(3)
            else:
                await self._send_response(writer, 400, "Invalid action")
                return
            await self._send_json(writer, {"status": "ok", "action": action})
        except Exception as e:
            log.error("LED API error: %s", e)
            await self._send_response(writer, 400, "Invalid request")

    async def _handle_api_config_update(self, writer, body):
        if not self.config:
            await self._send_response(writer, 503, "Config not available")
            return
        try:
            data = json.loads(body)
            for key, value in data.items():
                self.config.set(key, value)
            self.config.save()
            await self._send_json(writer, {"status": "ok"})
        except Exception as e:
            log.error("Config update error: %s", e)
            await self._send_response(writer, 400, "Invalid request")

    async def _handle_api_settings_save(self, writer, body):
        import machine  # local: keeps this module importable on a host
        try:
            data = json.loads(body)
            self._merge_settings(data)
            await self._send_json(writer, {"status": "ok", "message": "Rebooting"})
            await asyncio.sleep(1)
            machine.reset()
        except Exception as e:
            log.error("Settings save error: %s", e)
            await self._send_json(writer, {"status": "error", "message": str(e)})

    def _merge_settings(self, update):
        """
        Deep-merge the posted settings over the existing /config.json and
        save. The old version REPLACED the whole file with the browser's
        payload, silently force-enabling webhook and MQTT and randomizing
        the MQTT client id on every save. Now only the fields the settings
        page actually sends change, and an empty WiFi password field keeps
        the stored password.
        """
        from .config import _deep_merge
        existing = {}
        try:
            with open('/config.json', 'r') as f:
                existing = json.load(f)
        except Exception:
            pass
        try:
            sta = update.get('wifi', {}).get('sta', {})
            if not sta.get('password'):
                old = existing.get('wifi', {}).get('sta', {}).get('password', '')
                if old:
                    sta['password'] = old
        except AttributeError:
            pass
        merged = _deep_merge(existing, update)
        with open('/config.json', 'w') as f:
            json.dump(merged, f)
        return merged

    async def _handle_api_reboot(self, writer):
        import machine  # local: keeps this module importable on a host
        await self._send_json(writer, {"status": "ok", "message": "Rebooting"})
        await asyncio.sleep(1)
        machine.reset()

    async def _handle_api_upload(self, writer, headers, body):
        # Reject oversized uploads early (RAM safety). Code files should be
        # pushed with Thonny/mpremote anyway; this endpoint is for
        # config.json-sized files. (_handle_client already refused bodies
        # above _MAX_BODY before reading them.)
        if len(body) > _MAX_BODY:
            await self._send_json(writer, {"status": "error", "message": "File too large (limit 64 KB); use Thonny/mpremote for code"})
            return
        boundary = None
        content_type = headers.get('content-type', '')
        if 'boundary=' in content_type:
            boundary = content_type.split('boundary=', 1)[1].strip()
        if not boundary:
            await self._send_json(writer, {"status": "error", "message": "Invalid upload format"})
            return
        filename, file_bytes = self._parse_multipart(body, boundary.encode('utf-8'))
        if not filename or file_bytes is None:
            await self._send_json(writer, {"status": "error", "message": "Failed to parse file"})
            return
        # Sanitize: only a bare filename, written to /
        safe = filename.replace('\\', '/').split('/')[-1]
        if not safe or safe.startswith('.') or '..' in safe or '/' in safe:
            await self._send_json(writer, {"status": "error", "message": "Invalid filename"})
            return
        filepath = "/" + safe
        try:
            with open(filepath, "wb") as f:   # binary mode: no corrupt JPEGs
                f.write(file_bytes)
            log.info("OTA Upload: Saved %s (%d bytes)", filepath, len(file_bytes))
            await self._send_json(writer, {"status": "ok", "filename": safe})
        except Exception as e:
            await self._send_json(writer, {"status": "error", "message": str(e)})

    @staticmethod
    def _parse_multipart(body, boundary):
        """
        Parse a single-file multipart/form-data body entirely in bytes.

        The old version decoded the body as latin-1 and wrote it back in
        text mode (corrupting every binary upload) and raised
        UnboundLocalError when the filename header was missing.

        Returns (filename, file_bytes) or (None, None).
        """
        sep = b"--" + boundary
        end = body.find(b"\r\n" + sep)
        if end == -1:
            end = len(body)
        part = body[:end]
        header_end = part.find(b"\r\n\r\n")
        if header_end == -1:
            return None, None
        headers_bytes = part[:header_end]
        file_bytes = part[header_end + 4:]
        filename = None
        for line in headers_bytes.split(b"\r\n"):
            try:
                line_str = line.decode('utf-8')
            except Exception:
                line_str = line.decode('latin-1')
            if line_str.lower().startswith('content-disposition'):
                for token in line_str.split(';'):
                    token = token.strip()
                    if token.startswith('filename='):
                        filename = token[len('filename='):].strip('"')
        return filename, file_bytes

    async def _send_response(self, writer, status_code, message):
        status_messages = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
                           413: "Payload Too Large", 431: "Request Header Fields Too Large",
                           500: "Internal Server Error", 501: "Not Implemented", 503: "Service Unavailable"}
        status_text = status_messages.get(status_code, "Error")
        # Content-Length must count UTF-8 BYTES, not characters: these pages
        # contain emoji, so len(str) truncated the tail of every response.
        body = message.encode('utf-8')
        response = "HTTP/1.0 %d %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n\r\n" % (status_code, status_text, len(body))
        try:
            writer.write(response.encode('utf-8') + body)
            await writer.drain()
        except Exception:
            pass

    @staticmethod
    def _with_footer(html):
        """Module helper kept as a method for callers/tests."""
        return _with_footer(html)

    async def _send_html(self, writer, html):
        body = html.encode('utf-8')
        response = "HTTP/1.0 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: %d\r\n\r\n" % len(body)
        try:
            writer.write(response.encode('utf-8') + body)
            await writer.drain()
        except Exception:
            pass

    async def _send_json(self, writer, data):
        body = json.dumps(data).encode('utf-8')
        response = "HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body)
        try:
            writer.write(response.encode('utf-8') + body)
            await writer.drain()
        except Exception:
            pass
