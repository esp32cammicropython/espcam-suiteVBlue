"""
Utility functions for ESP32-CAM Suite.

Lightweight webhook sender optimized for MicroPython. Supports http:// and
https:// (encryption without certificate verification - the device has no
CA bundle; see SECURITY.md), and sends the request with a full-send loop
instead of a single socket.send() call (which can silently drop bytes of
large payloads).

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import socket
import gc

try:
    import ubinascii as _binascii
except ImportError:  # CPython host (tests / CI)
    import binascii as _binascii

from .log import get_logger

log = get_logger("utils")


def image_to_base64(jpeg_bytes):
    """
    Convert JPEG bytes to a base64 string.
    Optimized to avoid MemoryError on large images.
    """
    gc.collect()
    try:
        # b2a_base64 adds a trailing newline, so we strip it
        b64 = _binascii.b2a_base64(jpeg_bytes).decode("utf-8").strip()
        return b64
    except Exception as e:
        log.error("Base64 conversion failed: %s", e)
        return None


def parse_url(url):
    """
    Parse an http(s) URL into (scheme, host, port, path).

    Returns None for anything that is not a well-formed http/https URL.
    """
    if "://" not in url:
        return None
    scheme, url_part = url.split("://", 1)
    scheme = scheme.lower()
    if scheme not in ("http", "https") or not url_part:
        return None

    if "/" in url_part:
        host_part, path = url_part.split("/", 1)
        path = "/" + path
    else:
        host_part = url_part
        path = "/"

    if host_part.startswith("["):  # IPv6 literal (not supported on device)
        return None

    if ":" in host_part:
        host, _, port_str = host_part.rpartition(":")
        if not host or not port_str.isdigit():
            return None
        port = int(port_str)
    else:
        host = host_part
        port = 443 if scheme == "https" else 80

    if not host:
        return None
    return scheme, host, port, path


def _send_all(sock, data):
    """Loop until every byte is handed to the socket."""
    view = memoryview(data)
    while len(view):
        sent = sock.send(view)
        if sent == 0:
            raise RuntimeError("Socket connection broken during send")
        view = view[sent:]


def _post(url, content_type, body, timeout, collect=False):
    """
    POST ``body`` (bytes) to ``url`` with the given Content-Type.

    Shared socket path of send_webhook_json / send_webhook_bytes: TLS when
    the URL is https, a full-send loop, and only the status line read back.
    Returns True on HTTP 2xx.
    """
    parsed = parse_url(url)
    if parsed is None:
        log.error("Invalid URL: %r", url)
        return False
    scheme, host, port, path = parsed

    request = ("POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: %s\r\n"
               "Content-Length: %d\r\nConnection: close\r\n\r\n"
               % (path, host, content_type, len(body)))

    s = None
    try:
        log.info("Sending webhook to %s (%s)", host, scheme)
        if collect:
            gc.collect()                     # optional: before a large body

        addr = socket.getaddrinfo(host, port)[0][-1]
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(addr)

        if scheme == "https":
            try:
                import ssl
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.verify_mode = ssl.CERT_NONE  # no CA bundle on device
                s = context.wrap_socket(s)
            except Exception as e:
                log.error("TLS setup failed: %s", e)
                raise

        _send_all(s, request.encode("utf-8"))
        _send_all(s, body)

        # Read response (just enough to get the status line)
        response = s.recv(256).decode("utf-8", "replace")
        return _status_is_ok(response, host)

    except Exception as e:
        log.error("Webhook send error: %s", e)
        return False
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass
        if collect:
            gc.collect()


def send_webhook_json(url, payload, timeout=10):
    """
    Send a JSON payload to a webhook URL via raw sockets.

    Much more memory-efficient than urequests for ESP32.

    Args:
        url: Full webhook URL (e.g. "https://example.com/webhook")
        payload: Dictionary to send as JSON
        timeout: Connection timeout in seconds

    Returns:
        True if successful (HTTP 2xx), False otherwise
    """
    import json

    body = json.dumps(payload).encode("utf-8")
    return _post(url, "application/json", body, timeout, collect=True)


def send_webhook_bytes(url, data, content_type="application/octet-stream",
                       timeout=10):
    """
    POST raw bytes -- e.g. a JPEG as ``image/jpeg`` -- as the request body.

    Simplest possible "send a photo" form (no multipart boundary to build;
    small receivers read the raw body). Used by the doorbell when
    ``doorbell.send_photo`` is true.

    Returns:
        True if successful (HTTP 2xx), False otherwise
    """
    return _post(url, content_type, bytes(data), timeout)


def _status_is_ok(response, host):
    """Interpret the first response line; treat 2xx as success."""
    try:
        status_line = response.split("\r\n", 1)[0]
        parts = status_line.split(" ")
        if len(parts) >= 2 and parts[0].upper().startswith("HTTP/"):
            code = int(parts[1])
            if 200 <= code < 300:
                log.info("Webhook sent successfully")
                return True
            log.warning("Webhook failed, response: %s", status_line)
            return False
    except Exception:
        pass
    log.warning("Webhook got an unparseable response from %s", host)
    return False
