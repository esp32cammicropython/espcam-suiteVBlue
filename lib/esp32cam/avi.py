"""
MJPEG-in-AVI writer for MicroPython (ESP32-CAM).

Pure Python; needs only ``struct`` and ``time``.  The JPEG frames produced by
the camera are stored byte-for-byte (no re-encoding) inside a standard RIFF
AVI container, so VLC, Windows Media Player, macOS QuickTime and phones show
the correct duration and can seek.

How it stays robust
-------------------
The header is written first with zero sizes, every frame is appended as an
``00dc`` chunk, and the header (frame count, sizes, suggested buffer) is
re-patched every ``refresh_s`` seconds.  A recording that loses power or is
killed therefore still plays -- only the ``idx1`` index written at
``finalize()`` is missing, and players fall back to scanning the chunks.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""
import struct
import time

AVIF_HASINDEX = 0x10

try:
    _ticks_ms = time.ticks_ms            # MicroPython
    _ticks_diff = time.ticks_diff
except AttributeError:                   # CPython (tests and PC tools)
    _ticks_ms = lambda: int(time.monotonic() * 1000)
    _ticks_diff = lambda a, b: a - b


def jpeg_size(buf):
    """Return (width, height) parsed from a JPEG's SOF marker, else (0, 0).

    Works on ``bytes``, ``bytearray`` and ``memoryview``.  No copies of the
    image are made.
    """
    try:
        if bytes(buf[0:2]) != b"\xff\xd8":
            return (0, 0)
        i = 2
        n = len(buf)
        while i + 9 < n:
            if buf[i] != 0xFF:
                i += 1
                continue
            marker = buf[i + 1]
            if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            if marker == 0xDA:              # start of scan: no SOF found
                return (0, 0)
            seglen = struct.unpack(">H", bytes(buf[i + 2:i + 4]))[0]
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", bytes(buf[i + 5:i + 9]))
                return (w, h)
            i += 2 + seglen
    except (IndexError, ValueError, TypeError, struct.error):
        pass
    return (0, 0)


class AviWriter:
    """Incremental MJPEG/AVI writer.

    Usage::

        w = AviWriter("/sd/captures/video.avi", fps=5)
        w.start()
        for jpeg in frames:          # jpeg = bytes from the camera
            w.write_frame(jpeg)
        w.finalize(fps=measured_fps)

    ``width``/``height`` are optional; when omitted they are read from the
    first frame's JPEG header.  ``finalize(fps=...)`` stores the *measured*
    frame rate so the duration shown by players matches reality even when
    the SD card could not keep up with the target rate.
    """

    def __init__(self, path, fps=5.0, width=None, height=None, refresh_s=5.0):
        self.path = path
        self.fps = float(fps) if fps and fps > 0 else 5.0
        self.width = int(width) if width else 0
        self.height = int(height) if height else 0
        self.refresh_s = refresh_s
        self.frame_count = 0
        self.total_bytes = 0
        self.start_ms = None
        self.elapsed_ms = 0
        self.f = None
        self._pos = {}
        self._index = bytearray()
        self._max_frame = 0
        self._last_refresh = 0
        self._movi_base = 0
        self._movi_end = 0

    # ------------------------------------------------------------------
    def start(self):
        """Create the file and write the (zero-filled) headers."""
        self.f = open(self.path, "wb")
        self._write_headers()
        self._last_refresh = _ticks_ms()
        return self

    def measured_fps(self):
        if self.elapsed_ms <= 0:
            return 0.0
        return self.frame_count * 1000.0 / self.elapsed_ms

    def _rate_scale(self):
        """Return (scale, rate) representing self.fps as a ratio."""
        if self.fps >= 1 and abs(self.fps - round(self.fps)) < 0.01:
            return 1, int(round(self.fps))
        return 1000, max(1, int(round(self.fps * 1000)))

    def _set(self, pos, value):
        self.f.seek(pos)
        self.f.write(struct.pack("<I", value))

    def _write_headers(self):
        f = self.f
        scale, rate = self._rate_scale()
        usec = int(1000000 / self.fps)
        w, h = self.width, self.height
        f.seek(0)
        # RIFF .... AVI
        f.write(b"RIFF")
        self._pos["riff"] = f.tell()
        f.write(b"\0\0\0\0")
        f.write(b"AVI ")
        # LIST hdrl { avih, LIST strl { strh, strf }, LIST odml { dmlh } }
        f.write(b"LIST")
        self._pos["hdrl"] = f.tell()
        f.write(b"\0\0\0\0")
        f.write(b"hdrl")
        self._pos["avih"] = f.tell()
        f.write(b"avih")
        f.write(struct.pack("<I", 56))
        f.write(struct.pack("<14I", usec, 0, 0, 0, self.frame_count, 0, 1,
                            self._max_frame, w, h, 0, 0, 0, 0))
        f.write(b"LIST")
        self._pos["strl"] = f.tell()
        f.write(b"\0\0\0\0")
        f.write(b"strl")
        self._pos["strh"] = f.tell()
        f.write(b"strh")
        f.write(struct.pack("<I", 56))
        f.write(b"vidsMJPG")
        f.write(struct.pack("<IHH8I4h", 0, 0, 0, 0, scale, rate, 0,
                            self.frame_count, self._max_frame, 0xFFFFFFFF, 0,
                            0, 0, w, h))
        f.write(b"strf")                       # BITMAPINFOHEADER
        f.write(struct.pack("<I", 40))
        f.write(struct.pack("<IiiHH4sIiiII", 40, w, h, 1, 24, b"MJPG",
                            w * h * 3, 0, 0, 0, 0))
        odml_start = f.tell()
        f.write(b"LIST")
        self._pos["odml"] = f.tell()
        f.write(b"\0\0\0\0")
        f.write(b"odml")
        self._pos["dmlh"] = f.tell()
        f.write(b"dmlh")
        f.write(struct.pack("<I", 4))
        f.write(struct.pack("<I", self.frame_count))
        end = f.tell()
        self._set(self._pos["odml"], end - self._pos["odml"] - 4)
        self._set(self._pos["strl"], odml_start - self._pos["strl"] - 4)
        self._set(self._pos["hdrl"], end - self._pos["hdrl"] - 4)
        f.seek(end)
        # LIST movi { 00dc chunks ... }
        f.write(b"LIST")
        self._pos["movi"] = f.tell()
        f.write(b"\0\0\0\0")
        f.write(b"movi")
        self._movi_base = f.tell() - 4        # idx1 offsets are relative to 'movi'
        self._movi_end = f.tell()
        self._index = bytearray()

    # ------------------------------------------------------------------
    def write_frame(self, jpeg):
        """Append one JPEG frame. Returns the frame count so far."""
        if self.f is None:
            raise OSError("AviWriter not started")
        if not self.width:
            w, h = jpeg_size(jpeg)
            if w and h:
                self.width, self.height = w, h
                self._write_headers()          # nothing recorded yet: safe
        f = self.f
        f.seek(self._movi_end)
        size = len(jpeg)
        self._index += struct.pack("<4sIII", b"00dc", 0x10,
                                   self._movi_end - self._movi_base, size)
        f.write(b"00dc")
        f.write(struct.pack("<I", size))
        f.write(jpeg)
        self._movi_end += 8 + size
        if size & 1:                          # chunks are word-aligned
            f.write(b"\0")
            self._movi_end += 1
        self.frame_count += 1
        self.total_bytes += size
        if size > self._max_frame:
            self._max_frame = size
        now = _ticks_ms()
        if self.start_ms is None:
            self.start_ms = now
        self.elapsed_ms = _ticks_diff(now, self.start_ms)
        if self.refresh_s and _ticks_diff(now, self._last_refresh) >= int(self.refresh_s * 1000):
            self._refresh()
        return self.frame_count

    def _refresh(self):
        """Patch sizes and frame counts so the file is playable right now."""
        end = self._movi_end
        self._set(self._pos["movi"], end - self._pos["movi"] - 4)
        self._set(self._pos["riff"], end - self._pos["riff"] - 4)
        self._set(self._pos["avih"] + 8 + 16, self.frame_count)   # dwTotalFrames
        self._set(self._pos["avih"] + 8 + 28, self._max_frame)    # dwSuggestedBufferSize
        self._set(self._pos["strh"] + 8 + 32, self.frame_count)   # dwLength
        self._set(self._pos["strh"] + 8 + 36, self._max_frame)    # dwSuggestedBufferSize
        self._set(self._pos["dmlh"] + 8, self.frame_count)
        self._last_refresh = _ticks_ms()
        self.f.seek(end)

    def finalize(self, fps=None):
        """Write the idx1 index, patch all header fields and close.

        ``fps`` should be the *measured* frame rate (frames / elapsed
        seconds); when omitted the nominal rate from the constructor is used.
        Returns the number of frames written.
        """
        if self.f is None:
            return 0
        if fps and fps > 0:
            self.fps = float(fps)
        f = self.f
        f.seek(self._movi_end)
        f.write(b"idx1")
        f.write(struct.pack("<I", len(self._index)))
        f.write(self._index)
        end = f.tell()
        scale, rate = self._rate_scale()
        self._set(self._pos["avih"] + 8 + 0, int(1000000 / self.fps))   # dwMicroSecPerFrame
        self._set(self._pos["avih"] + 8 + 12, AVIF_HASINDEX)
        self._set(self._pos["avih"] + 8 + 16, self.frame_count)
        self._set(self._pos["avih"] + 8 + 28, self._max_frame)
        self._set(self._pos["strh"] + 8 + 20, scale)                    # dwScale
        self._set(self._pos["strh"] + 8 + 24, rate)                     # dwRate
        self._set(self._pos["strh"] + 8 + 32, self.frame_count)         # dwLength
        self._set(self._pos["strh"] + 8 + 36, self._max_frame)
        self._set(self._pos["dmlh"] + 8, self.frame_count)
        self._set(self._pos["movi"], self._movi_end - self._pos["movi"] - 4)
        self._set(self._pos["riff"], end - self._pos["riff"] - 4)
        f.close()
        self.f = None
        return self.frame_count


def avi_info(path):
    """Return a dict describing an AVI file (PC-side helper for tests/tools).

    Reads the whole file; only meant for recordings downloaded to a computer.
    """
    with open(path, "rb") as f:
        data = f.read()
    info = {"frames": 0, "header_frames": 0, "fps": 0.0, "width": 0,
            "height": 0, "index": 0, "riff_ok": False, "riff_size": 0,
            "file_size": len(data)}
    info["riff_ok"] = data[0:4] == b"RIFF" and data[8:12] == b"AVI "
    info["riff_size"] = struct.unpack_from("<I", data, 4)[0]
    p = data.find(b"avih")
    if p > 0:
        v = struct.unpack_from("<14I", data, p + 8)
        info["usec_per_frame"] = v[0]
        info["flags"] = v[3]
        info["header_frames"] = v[4]
        info["width"], info["height"] = v[8], v[9]
    p = data.find(b"strh")
    if p > 0:
        scale, rate = struct.unpack_from("<II", data, p + 8 + 20)
        info["fps"] = rate / float(scale) if scale else 0.0
    p = data.find(b"movi")
    if p > 0:
        pos = p + 4
        end = data.find(b"idx1", p)
        if end < 0:
            end = len(data)
        while pos + 8 <= end:
            size = struct.unpack_from("<I", data, pos + 4)[0]
            if data[pos:pos + 4] == b"00dc":
                info["frames"] += 1
            pos += 8 + size + (size & 1)
    info["index"] = data.count(b"idx1")
    return info


def avi_frames(data):
    """Split MJPEG-in-AVI bytes into JPEG frames.

    Returns ``(frames, usec_per_frame)``: the bytes of every ``00dc`` chunk
    inside ``LIST movi`` (the JPEGs exactly as ``AviWriter.write_frame``
    stored them) and ``avih.dwMicroSecPerFrame`` (0 when absent).

    This is the Python mirror of the walk the gallery page's JavaScript
    player does in the browser (httpd_async._GALLERY_PLAYER_JS); the host
    tests use it to guarantee that every file AviWriter produces splits
    back into complete JPEGs. PC-side helper (reads the whole file).
    """
    data = bytes(data)
    frames = []
    usec = 0
    pos = 12
    movi = -1
    n = len(data)
    if n < 12 or data[0:4] != b"RIFF" or data[8:12] != b"AVI ":
        raise ValueError("not an AVI file")
    # Top level: LIST hdrl (avih nested inside), LIST movi (the frames), idx1.
    while pos + 8 <= n:
        cid = data[pos:pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        if size == 0:
            break
        if cid == b"LIST" and data[pos + 8:pos + 12] == b"hdrl":
            q = pos + 12
            end = min(n, pos + 8 + size)
            while q + 8 <= end:
                if data[q:q + 4] == b"avih":
                    usec = struct.unpack_from("<I", data, q + 8)[0]
                    break
                s = struct.unpack_from("<I", data, q + 4)[0]
                q += 8 + s + (s & 1)
        elif cid == b"LIST" and data[pos + 8:pos + 12] == b"movi":
            movi = pos + 12                  # chunk data starts after 'movi'
            break
        pos += 8 + size + (size & 1)         # chunks are word-aligned
    if movi < 0:
        raise ValueError("no movi chunk")
    pos = movi
    while pos + 8 <= n:
        cid = data[pos:pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        if cid == b"idx1":
            break
        if cid in (b"00dc", b"00db"):
            frames.append(data[pos + 8:pos + 8 + size])
        if size == 0:
            break
        pos += 8 + size + (size & 1)
    if not frames:
        raise ValueError("no video chunks")
    return frames, usec
