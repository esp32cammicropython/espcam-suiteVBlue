#!/usr/bin/env python3
"""
Board test: exercise a running ESP32-CAM over HTTP from a PC (stdlib only).

    python tools/test_board.py --host 192.168.1.50 [--port 80]
        [--record-seconds 6] [--keep] [--bench]

Each check prints PASS or FAIL; the exit code is 1 when any check failed.

  1. GET  /api/status               -> 200, JSON, has "version"
  2. GET  /                         -> 200
  3. GET  /capture                  -> body starts with the JPEG SOI marker
  4. GET  /mjpeg                    -> >= 3 multipart parts containing a JPEG SOI
  5. POST /api/video/start          -> wait --record-seconds ->
     POST /api/video/stop           -> /api/video/status reports frames > 0
  6. GET  /api/gallery              -> lists the new recording
  7. GET  /gallery/download?name=   -> saved to a temp dir; a .avi is verified
                                       with esp32cam.avi.avi_info (riff_ok, frames)
  8. POST /api/gallery/delete       -> removed again (skipped with --keep)

--bench additionally measures the stream frame rate over 5 s (JPEG SOI
markers per second) and prints a markdown table row for the README's
Performance table (Resolution | Stream fps | Record fps | Notes).

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import argparse
import json
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request

_SOI = b"\xff\xd8\xff"           # JPEG start of image + next marker
_USER_AGENT = {"User-Agent": "esp32cam-suite-board-test/2.0"}


def _request(url, method="GET", body=None, timeout=10):
    """Return (status, headers, body_bytes); status is None on a network error."""
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in _USER_AGENT.items():
        req.add_header(k, v)
    if body is not None and not req.has_header("Content-Type"):
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        try:
            data = e.read()
        except Exception:
            data = b""
        return e.code, dict(e.headers or {}), data
    except (urllib.error.URLError, socket.timeout, OSError) as e:
        return None, {}, str(e).encode("utf-8")


def _post_json(url, payload, timeout=10):
    return _request(url, "POST", json.dumps(payload).encode("utf-8"), timeout)


def _json(body):
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _read_stream(url, seconds):
    """Read a multipart MJPEG stream for `seconds`; return (parts, bytes)."""
    parts = 0
    total = 0
    tail = b""
    req = urllib.request.Request(url)
    for k, v in _USER_AGENT.items():
        req.add_header(k, v)
    try:
        resp = urllib.request.urlopen(req, timeout=5)
    except (urllib.error.URLError, socket.timeout, OSError) as e:
        raise IOError(str(e))
    try:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                chunk = resp.read(4096)
            except (socket.timeout, OSError):   # no TimeoutError: not a builtin on this firmware
                break
            if not chunk:
                break
            total += len(chunk)
            data = tail + chunk
            parts += data.count(_SOI)
            tail = data[-2:]          # a marker split across chunks
    finally:
        resp.close()
    return parts, total


class BoardTest:
    def __init__(self, base, record_seconds, keep, bench):
        self.base = base.rstrip("/")
        self.record_seconds = record_seconds
        self.keep = keep
        self.bench = bench
        self.results = []
        self.recorded = None        # name of the recording made by step 5
        self.record_fps = None
        self.resolution = None
        self.tmpdir = None

    # -- reporting ---------------------------------------------------------
    def pass_(self, name, detail=""):
        self.results.append((name, True))
        print("PASS  %s%s" % (name, (": " + detail) if detail else ""))

    def fail(self, name, detail=""):
        self.results.append((name, False))
        print("FAIL  %s%s" % (name, (": " + detail) if detail else ""))

    @property
    def ok(self):
        return all(ok for (_n, ok) in self.results)

    # -- checks ------------------------------------------------------------
    def check_status(self):
        status, _h, body = _request(self.base + "/api/status")
        data = _json(body) if status == 200 else None
        if status != 200:
            self.fail("GET /api/status", "HTTP %s" % status)
            return
        if not isinstance(data, dict):
            self.fail("GET /api/status", "body is not JSON")
            return
        if not data.get("version"):
            self.fail("GET /api/status", "JSON has no 'version' key")
            return
        self.pass_("GET /api/status", "HTTP 200, JSON, version %s (build %s)"
                   % (data.get("version"), data.get("build")))
        # Resolution for the bench row (best effort; config secrets are stripped server-side)
        s2, _h2, b2 = _request(self.base + "/api/config")
        cfg = _json(b2) if s2 == 200 else None
        if isinstance(cfg, dict):
            cam = cfg.get("camera") or {}
            self.resolution = cam.get("frame_size")

    def check_index(self):
        status, _h, _body = _request(self.base + "/")
        if status == 200:
            self.pass_("GET /", "HTTP 200")
        else:
            self.fail("GET /", "HTTP %s" % status)

    def check_capture(self):
        status, _h, body = _request(self.base + "/capture")
        if status == 200 and body[:2] == b"\xff\xd8":
            self.pass_("GET /capture", "JPEG SOI, %d bytes" % len(body))
        else:
            self.fail("GET /capture", "HTTP %s, body starts with %r"
                      % (status, body[:4] if isinstance(body, bytes) else body))

    def check_stream(self, seconds=3.0):
        try:
            parts, total = _read_stream(self.base + "/mjpeg", seconds)
        except IOError as e:
            self.fail("GET /mjpeg", str(e))
            return None
        if parts >= 3:
            self.pass_("GET /mjpeg", "%d JPEG parts, %d bytes in %.0f s"
                       % (parts, total, seconds))
        else:
            self.fail("GET /mjpeg", "only %d JPEG parts in %.0f s" % (parts, seconds))
        return parts / seconds if seconds > 0 else 0.0

    def check_record(self):
        if not self.record_seconds:
            print("SKIP  record (disabled with --record-seconds 0)")
            return
        seconds = max(2, int(self.record_seconds))
        payload = {"fps": 5, "duration": seconds + 30}
        status, _h, body = _post_json(self.base + "/api/video/start", payload)
        data = _json(body)
        if status != 200 or not isinstance(data, dict) or data.get("status") != "ok":
            self.fail("POST /api/video/start", "HTTP %s %s"
                      % (status, (data or {}).get("message", body[:80])))
            return
        self.recorded = data.get("file")
        print("      recording %s for %d s..." % (self.recorded, seconds))
        time.sleep(seconds)
        status, _h, body = _post_json(self.base + "/api/video/stop", {})
        data = _json(body)
        if status != 200 or not isinstance(data, dict) or data.get("status") != "ok":
            self.fail("POST /api/video/stop", "HTTP %s %s" % (status, body[:80]))
            return
        status, _h, body = _request(self.base + "/api/video/status")
        st = _json(body) if status == 200 else None
        if not isinstance(st, dict):
            self.fail("GET /api/video/status", "HTTP %s" % status)
            return
        frames = st.get("frame_count")
        if isinstance(frames, int) and frames > 0:
            self.record_fps = st.get("measured_fps")
            self.pass_("record/stop", "%d frames, %.2f fps measured, stopped: %s, %s"
                       % (frames, self.record_fps or 0.0, st.get("stopped_reason"),
                          st.get("size") or "size unknown"))
        else:
            self.fail("GET /api/video/status", "frames=%r (status %s)" % (frames, st))

    def check_gallery_list(self):
        status, _h, body = _request(self.base + "/api/gallery")
        data = _json(body) if status == 200 else None
        if not isinstance(data, dict) or "files" not in data:
            self.fail("GET /api/gallery", "HTTP %s, unexpected body" % status)
            return None
        names = [f.get("name") for f in data["files"] if isinstance(f, dict)]
        if self.recorded and self.recorded not in names:
            self.fail("GET /api/gallery", "%s not listed (%d files)" % (self.recorded, len(names)))
            return None
        self.pass_("GET /api/gallery", "%d files, newest first: %s"
                   % (len(names), names[:3]))

    def check_download(self):
        if not self.recorded:
            self.fail("GET /gallery/download", "no recording to download")
            return
        name = self.recorded
        url = "%s/gallery/download?name=%s" % (self.base, name)
        status, headers, body = _request(url, timeout=60)
        if status != 200 or not body:
            self.fail("GET /gallery/download", "HTTP %s" % status)
            return
        expected = headers.get("Content-Length")
        if expected and int(expected) != len(body):
            self.fail("GET /gallery/download", "Content-Length %s != %d bytes" % (expected, len(body)))
            return
        ctype = headers.get("Content-Type", "")
        self.tmpdir = tempfile.mkdtemp(prefix="esp32cam-boardtest-")
        path = os.path.join(self.tmpdir, name)
        with open(path, "wb") as fh:
            fh.write(body)
        detail = "%d bytes, %s -> %s" % (len(body), ctype, path)
        if name.lower().endswith(".avi"):
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                            "..", "lib"))
            try:
                from esp32cam.avi import avi_info
            except ImportError as e:
                self.fail("GET /gallery/download", "avi_info not importable: %s" % e)
                return
            info = avi_info(path)
            fps = info.get("fps") or 0.0
            duration = (info["frames"] / fps) if fps else 0.0
            detail += " | riff_ok=%s frames=%d fps=%.2f duration=%.2fs %dx%d" % (
                info["riff_ok"], info["frames"], fps, duration,
                info["width"], info["height"])
            if not info["riff_ok"] or info["frames"] < 1:
                self.fail("GET /gallery/download", detail)
                return
        self.pass_("GET /gallery/download", detail)

    def check_delete(self):
        if self.keep:
            print("SKIP  delete (--keep); file kept at %s"
                  % (os.path.join(self.tmpdir, self.recorded) if self.tmpdir else "?"))
            return
        if not self.recorded:
            self.fail("POST /api/gallery/delete", "no recording to delete")
            return
        status, _h, body = _post_json(self.base + "/api/gallery/delete",
                                      {"name": self.recorded})
        data = _json(body)
        if status != 200 or not isinstance(data, dict) or data.get("status") != "ok":
            self.fail("POST /api/gallery/delete", "HTTP %s %s" % (status, body[:80]))
            return
        _s, _h2, body = _request(self.base + "/api/gallery")
        names = [f.get("name") for f in (_json(body) or {}).get("files", [])]
        if self.recorded in names:
            self.fail("POST /api/gallery/delete", "%s still listed" % self.recorded)
            return
        self.pass_("POST /api/gallery/delete", "removed %s (+ sidecar)" % self.recorded)

    def bench_row(self, stream_fps):
        print()
        print("Performance row (paste into README.md):")
        print("| %s | %s | %s | %s |" % (
            self.resolution or "?",
            "%.1f" % stream_fps if stream_fps is not None else "measure with `python tools/test_board.py --bench`",
            ("%.1f" % self.record_fps) if self.record_fps else "measure with `python tools/test_board.py --bench`",
            "5 s stream sample%s" % (", %d s recording" % self.record_seconds
                                     if self.record_seconds else "")))

    # -- runner ------------------------------------------------------------
    def run(self):
        print("Board test against %s" % self.base)
        self.check_status()
        self.check_index()
        self.check_capture()
        stream_fps = self.check_stream(5.0 if self.bench else 3.0)
        if self.bench and stream_fps is not None:
            print("      stream rate: %.1f fps over 5 s" % stream_fps)
        self.check_record()
        self.check_gallery_list()
        self.check_download()
        self.check_delete()
        if self.bench:
            self.bench_row(stream_fps)
        print()
        failed = [n for (n, ok) in self.results if not ok]
        if failed:
            print("RESULT: %d check(s) failed: %s" % (len(failed), ", ".join(failed)))
            return 1
        print("RESULT: all %d checks passed" % len(self.results))
        return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Exercise an ESP32-CAM suite board over HTTP.")
    ap.add_argument("--host", required=True, help="board IP or hostname, e.g. 192.168.1.50")
    ap.add_argument("--port", type=int, default=80, help="HTTP port (default 80)")
    ap.add_argument("--record-seconds", type=int, default=6,
                    help="recording length for the record/stop check (0 skips it)")
    ap.add_argument("--keep", action="store_true",
                    help="keep the downloaded recording and skip the delete check")
    ap.add_argument("--bench", action="store_true",
                    help="measure the stream fps over 5 s and print a markdown row")
    args = ap.parse_args(argv)

    host = args.host
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.rstrip("/")
    base = "http://%s:%d" % (host, args.port)
    return BoardTest(base, args.record_seconds, args.keep, args.bench).run()


if __name__ == "__main__":
    sys.exit(main())
