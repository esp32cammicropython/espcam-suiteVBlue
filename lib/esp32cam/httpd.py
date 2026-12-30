"""
Minimal (safe-mode) HTTP server for ESP32-CAM.

This is the crash-fallback and the plain "streamer" (sync) mode server.
It provides the essentials honestly and nothing else:

- /            small status page with live diagnostics
- /stream      page with the live MJPEG stream + snapshot button
- /mjpeg       the MJPEG stream itself
- /capture     single JPEG snapshot (auto-saved to the gallery)
- /api/*       status, diagnostics, battery, config (secrets stripped),
               LED control, reboot

The FULL control panel / settings / gallery / OTA UI lives in
httpd_async.py (used by the streamer_async and video modes). The previous
version of this file returned 501 for everything while its docstring still
claimed MJPEG, settings, gallery and OTA - a fallback that could not
stream. That claim is gone; this server really streams.

Method signatures (start/serve_forever/_handle_get/_handle_post/_send_*)
are kept compatible because apps/setup_app.py subclasses this class.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import socket
import gc
import json
import time
from .log import get_logger

log = get_logger("httpd")


class HTTPError(Exception):
    """HTTP server error."""
    pass


def _status_page_html(title, subtitle):
    """Small ASCII-only status page (no emoji: no UTF-8 length traps)."""
    html = """<!DOCTYPE html>
<html>
<head>
    <title>%(title)s</title>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: Arial, sans-serif; margin: 20px; background: #f4f4f9; color: #333; }
        h1 { font-size: 1.4em; } .sub { color: #666; font-size: 0.9em; margin-bottom: 18px; }
        .card { background: #fff; padding: 16px; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); margin-bottom: 14px; }
        .diag-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
        .diag-item { background: #f8f9fa; padding: 12px; border-radius: 6px; border-left: 4px solid #007bff; }
        .diag-label { font-size: 11px; color: #666; text-transform: uppercase; }
        .diag-value { font-size: 16px; font-weight: bold; }
        button { padding: 10px 18px; margin: 4px; cursor: pointer; background: #007bff; color: white; border: none; border-radius: 4px; font-size: 14px; }
        button.danger { background: #dc3545; }
        #battery { font-weight: bold; margin-top: 8px; }
    </style>
</head>
<body>
    <h1>%(title)s</h1>
    <div class="sub">%(subtitle)s</div>
    <div class="card"><h2>System</h2>
        <div class="diag-grid">
            <div class="diag-item"><div class="diag-label">WiFi</div><div class="diag-value" id="diag-wifi">Loading...</div></div>
            <div class="diag-item"><div class="diag-label">Free RAM</div><div class="diag-value" id="diag-ram">Loading...</div></div>
            <div class="diag-item"><div class="diag-label">SD Card</div><div class="diag-value" id="diag-sd">Loading...</div></div>
            <div class="diag-item"><div class="diag-label">Uptime</div><div class="diag-value" id="diag-uptime">Loading...</div></div>
        </div>
        <div id="battery"></div>
    </div>
    <div class="card"><h2>Actions</h2>
        <a href="/stream"><button>Live Stream</button></a>
        <a href="/capture" target="_blank"><button>Take Snapshot</button></a>
        <button onclick="controlLED('on')">LED On</button>
        <button onclick="controlLED('off')">LED Off</button>
        <button class="danger" onclick="rebootDevice()">Reboot</button>
    </div>
    <script>
        function refresh() {
            fetch('/api/diagnostics').then(r => r.json()).then(d => {
                document.getElementById('diag-wifi').innerText =
                    d.wifi.connected ? ('Connected (' + d.wifi.mode + ')') : 'Disconnected';
                document.getElementById('diag-ram').innerText = d.ram.free_kb + ' KB';
                document.getElementById('diag-sd').innerText =
                    d.sd.mounted ? d.sd.free_str + ' free' : 'Not mounted';
                document.getElementById('diag-uptime').innerText = d.uptime_str;
            }).catch(e => {});
            fetch('/api/battery').then(r => r.json()).then(d => {
                document.getElementById('battery').innerText =
                    (d.enabled && d.voltage !== null) ? ('Battery: ' + d.voltage + 'V (' + d.percentage + '%%)') : '';
            }).catch(e => {});
        }
        function controlLED(action) {
            fetch('/api/led', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({action: action}) });
        }
        function rebootDevice() {
            if (confirm('Reboot the device?')) { fetch('/api/reboot', { method: 'POST' }); }
        }
        refresh(); setInterval(refresh, 5000);
    </script>
</body>
</html>""" % {"title": title, "subtitle": subtitle}
    return html


class HTTPServer:
    """Minimal HTTP server for safe mode / sync streamer mode."""

    def __init__(self, camera=None, led=None, config=None, battery=None,
                 diagnostics=None):
        self.camera = camera
        self.led = led
        self.config = config
        self.battery = battery
        self.diagnostics = diagnostics
        self._server_socket = None
        self._running = False
        self._port = 80

    # ------------------------------------------------------------------
    # Encoding helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _content_length(text):
        """Number of BYTES (not characters) of the UTF-8 encoded body."""
        return len(text.encode("utf-8"))

    @staticmethod
    def _request_body(request):
        """Return the body part of a raw HTTP request string."""
        idx = request.find("\r\n\r\n")
        if idx == -1:
            return ""
        return request[idx + 4:]

    def _public_config(self):
        """
        Config dict with secrets stripped (unless httpd.expose_secrets is
        explicitly true). Previously GET /api/config returned the WiFi
        password to anyone on the network.
        """
        if not self.config:
            return {}
        data = self.config.as_dict()
        if self.config.get("httpd.expose_secrets", False):
            return data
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

    # ------------------------------------------------------------------
    # Server lifecycle
    # ------------------------------------------------------------------
    def start(self, port=80):
        if self._running:
            log.warning("Server already running")
            return
        self._port = port
        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_socket.bind(("0.0.0.0", port))
        self._server_socket.listen(5)
        try:
            self._server_socket.settimeout(1.0)
        except Exception:
            pass
        self._running = True
        log.info("HTTP server started on port %d", port)

    def serve_forever(self):
        log.info("Serving requests...")
        while self._running:
            try:
                client_socket, addr = self._server_socket.accept()
                log.debug("Connection from %s", addr)
                self._handle_client(client_socket)
            except OSError as e:
                if e.args and len(e.args) > 0 and e.args[0] in (116, 11, 110):
                    continue  # accept timeout
                log.error("Server OSError: %s", e)
                time.sleep(0.1)
            except Exception as e:
                log.error("Server error: %s", e)
                time.sleep(0.1)

    def stop(self):
        self._running = False
        if self._server_socket:
            try:
                self._server_socket.close()
            except Exception as e:
                log.error("Failed to close server socket: %s", e)
            self._server_socket = None
        log.info("HTTP server stopped")

    # ------------------------------------------------------------------
    # Request routing
    # ------------------------------------------------------------------
    def _handle_client(self, client_socket):
        try:
            try:
                client_socket.settimeout(5.0)
            except Exception:
                pass
            raw_data = client_socket.recv(4096)
            try:
                request = raw_data.decode("utf-8")
            except Exception:
                request = raw_data.decode("latin-1")
            if not request:
                return
            lines = request.split("\n")
            if not lines:
                return
            request_line = lines[0]
            parts = request_line.split(" ")
            if len(parts) < 2:
                return
            method = parts[0]
            path = parts[1]
            log.debug("%s %s", method, path)
            if method == "GET":
                self._handle_get(client_socket, path)
            elif method == "POST":
                self._handle_post(client_socket, path, request)
            else:
                self._send_response(client_socket, 405, "Method Not Allowed")
        except OSError as e:
            log.debug("Client handler OSError (likely disconnect): %s", e)
        except Exception as e:
            log.error("Client handler error: %s", e)
        finally:
            try:
                client_socket.close()
            except Exception:
                pass

    def _handle_get(self, client_socket, path):
        if path == "/":
            self._serve_status_page(client_socket)
        elif path == "/stream":
            self._serve_stream_page(client_socket)
        elif path == "/mjpeg":
            self._serve_mjpeg_stream(client_socket)
        elif path == "/capture":
            self._serve_snapshot(client_socket)
        elif path == "/api/snap":
            self._handle_api_snap(client_socket)
        elif path == "/api/status":
            self._serve_api_status(client_socket)
        elif path == "/api/config":
            self._serve_api_config(client_socket)
        elif path == "/api/battery":
            self._serve_api_battery(client_socket)
        elif path == "/api/diagnostics":
            self._serve_api_diagnostics(client_socket)
        else:
            self._send_response(client_socket, 404, "Not Found")

    def _handle_post(self, client_socket, path, request):
        if path == "/api/led":
            self._handle_api_led(client_socket, request)
        elif path == "/api/reboot":
            self._handle_api_reboot(client_socket)
        else:
            self._send_response(client_socket, 404, "Not Found")

    # ------------------------------------------------------------------
    # Response helpers (byte-safe Content-Length)
    # ------------------------------------------------------------------
    def _send_response(self, client_socket, status_code, message):
        status_messages = {200: "OK", 400: "Bad Request", 404: "Not Found",
                           405: "Method Not Allowed", 500: "Internal Server Error",
                           501: "Not Implemented", 503: "Service Unavailable"}
        status_text = status_messages.get(status_code, "Error")
        body = message.encode("utf-8")
        header = ("HTTP/1.0 %d %s\r\nContent-Type: text/plain\r\n"
                  "Content-Length: %d\r\n\r\n" % (status_code, status_text,
                                                  len(body)))
        try:
            client_socket.send(header.encode("utf-8") + body)
        except Exception:
            pass

    def _send_html(self, client_socket, html):
        body = html.encode("utf-8")
        header = ("HTTP/1.0 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                  "Content-Length: %d\r\n\r\n" % len(body))
        try:
            client_socket.send(header.encode("utf-8") + body)
        except Exception:
            pass

    def _send_json(self, client_socket, data):
        body = json.dumps(data).encode("utf-8")
        header = ("HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n"
                  "Content-Length: %d\r\n\r\n" % len(body))
        try:
            client_socket.send(header.encode("utf-8") + body)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    def _status_page(self):
        return _status_page_html(
            "ESP32-CAM (Safe Mode)",
            "Minimal sync server. For the full control panel, set "
            "app.mode to streamer_async or video in config.json.")

    def _serve_status_page(self, client_socket):
        self._send_html(client_socket, self._status_page())

    def _stream_page(self):
        html = """<!DOCTYPE html>
<html>
<head>
    <title>ESP32-CAM Live Stream</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: sans-serif; background: #222; color: #fff; text-align: center; margin: 0; padding: 10px; }
        img { max-width: 100%; border: 2px solid #555; border-radius: 4px; }
        button { padding: 12px 24px; font-size: 16px; margin: 15px 5px; cursor: pointer; background: #007bff; color: white; border: none; border-radius: 4px; }
        button:disabled { background: #555; cursor: not-allowed; }
        #snap-status { min-height: 24px; font-size: 14px; color: #28a745; }
    </style>
</head>
<body>
    <h1>Live Stream</h1>
    <img src="/mjpeg" id="stream">
    <br>
    <button onclick="takeSnapshot()" id="snap-btn">Take Snapshot</button>
    <button onclick="location.href='/'">Back</button>
    <div id="snap-status"></div>
    <script>
        function takeSnapshot() {
            var btn = document.getElementById('snap-btn');
            var stream = document.getElementById('stream');
            var status = document.getElementById('snap-status');
            btn.disabled = true; status.innerText = 'Saving...';
            var savedSrc = stream.src; stream.src = '';
            fetch('/api/snap').then(r => r.json()).then(d => {
                status.innerText = d.status === 'saved' ? 'Saved to gallery' : ('Failed: ' + (d.message || 'error'));
            }).catch(e => { status.innerText = 'Error: ' + e; })
            .then(() => { stream.src = savedSrc; btn.disabled = false; });
        }
    </script>
</body>
</html>"""
        return html

    def _serve_stream_page(self, client_socket):
        self._send_html(client_socket, self._stream_page())

    # ------------------------------------------------------------------
    # Camera endpoints
    # ------------------------------------------------------------------
    def _serve_mjpeg_stream(self, client_socket):
        if not self.camera or not self.camera.is_initialized():
            self._send_response(client_socket, 503, "Camera not available")
            return
        if self.led and self.led.should_flash_on_capture():
            self.led.flash(100)
        boundary = "frame"
        header = ("HTTP/1.0 200 OK\r\n"
                  "Content-Type: multipart/x-mixed-replace; boundary=%s\r\n"
                  "Cache-Control: no-cache\r\nPragma: no-cache\r\n\r\n"
                  % boundary)
        try:
            client_socket.send(header.encode("utf-8"))
        except Exception as e:
            log.error("Failed to send MJPEG header: %s", e)
            return
        # No gc.collect() per frame (the camera collects every 300 captures):
        # two full collections per frame stalled every other client of the
        # single-threaded server.
        while self._running:
            try:
                jpeg = self.camera.capture()
                if jpeg is None:
                    time.sleep_ms(100)
                    continue
                frame_header = ("--%s\r\nContent-Type: image/jpeg\r\n"
                                "Content-Length: %d\r\n\r\n"
                                % (boundary, len(jpeg)))
                # one send() per frame: header + JPEG + CRLF in a single buffer
                client_socket.send(b"".join((frame_header.encode("utf-8"), jpeg, b"\r\n")))
                del jpeg
                time.sleep_ms(50)
            except Exception as e:
                log.debug("Stream client disconnected: %s", e)
                break

    def _serve_snapshot(self, client_socket):
        if not self.camera or not self.camera.is_initialized():
            self._send_response(client_socket, 503, "Camera not available")
            return
        jpeg = self.camera.capture()
        if jpeg is None:
            self._send_response(client_socket, 500, "Capture failed")
            return
        try:
            header = ("HTTP/1.0 200 OK\r\nContent-Type: image/jpeg\r\n"
                      "Content-Length: %d\r\nCache-Control: no-cache\r\n\r\n"
                      % len(jpeg))
            client_socket.send(header.encode("utf-8") + jpeg)
        except Exception as e:
            log.error("Failed to send snapshot: %s", e)
        finally:
            self._save_to_gallery(jpeg, "snapshot")
            del jpeg

    def _save_to_gallery(self, jpeg, prefix):
        """Save a JPEG to the SD gallery if enabled; returns filename/None."""
        if not self.config or not self.config.get("sd.enabled", True):
            return None
        try:
            from .sd import SDManager
            sd = SDManager(cfg=self.config)
            if sd.mount():
                return sd.save_image(jpeg, prefix=prefix)
        except Exception as e:
            log.error("SD save failed: %s", e)
        return None

    # ------------------------------------------------------------------
    # API endpoints
    # ------------------------------------------------------------------
    def _handle_api_snap(self, client_socket):
        if not self.camera or not self.camera.is_initialized():
            self._send_json(client_socket, {"status": "error",
                                            "message": "camera not available"})
            return
        jpeg = self.camera.capture()
        if jpeg is None:
            self._send_json(client_socket, {"status": "error",
                                            "message": "capture failed"})
            return
        saved_path = self._save_to_gallery(jpeg, "snapshot")
        del jpeg
        if saved_path:
            self._send_json(client_socket, {"status": "saved",
                                            "file": saved_path})
        else:
            self._send_json(client_socket, {"status": "error",
                                            "message": "SD save failed "
                                                       "(or SD disabled)"})

    def _serve_api_status(self, client_socket):
        self._send_json(client_socket, {
            "server": "safe_mode",
            "camera_initialized": self.camera.is_initialized() if self.camera else False,
            "led_available": self.led.is_available() if self.led else False,
            "led_on": self.led.is_on() if self.led else False,
        })

    def _serve_api_config(self, client_socket):
        self._send_json(client_socket, self._public_config())

    def _serve_api_battery(self, client_socket):
        if self.battery:
            self._send_json(client_socket, self.battery.get_status())
        else:
            self._send_json(client_socket, {"enabled": False, "voltage": None,
                                            "percentage": None, "low": False})

    def _serve_api_diagnostics(self, client_socket):
        if self.diagnostics:
            self._send_json(client_socket, self.diagnostics.get_all())
        else:
            self._send_json(client_socket, {
                "server": "safe_mode",
                "uptime_seconds": 0, "uptime_str": "N/A",
                "ram": {"free_kb": gc.mem_free() // 1024, "percent_used": 0},
                "sd": {"mounted": False, "free_str": "N/A"},
                "wifi": {"connected": False, "rssi_str": "N/A", "ip": "N/A"}
            })

    def _handle_api_led(self, client_socket, request):
        if not self.led:
            self._send_response(client_socket, 503, "LED not available")
            return
        try:
            data = json.loads(self._request_body(request))
            action = data.get("action", "")
            if action == "on":
                self.led.on()
            elif action == "off":
                self.led.off()
            elif action == "flash":
                self.led.flash(100)
            elif action == "blink":
                self.led.blink(3)
            else:
                self._send_response(client_socket, 400, "Invalid action")
                return
            self._send_json(client_socket, {"status": "ok", "action": action})
        except Exception as e:
            log.error("LED API error: %s", e)
            self._send_response(client_socket, 400, "Invalid request")

    def _handle_api_reboot(self, client_socket):
        import machine  # local: keeps this module importable on a host
        self._send_json(client_socket, {"status": "ok", "message": "Rebooting"})
        time.sleep(1)
        machine.reset()
