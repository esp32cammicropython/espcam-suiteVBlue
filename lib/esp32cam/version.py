"""
Suite version, kept in a tiny module of its own.

Importing this must stay side-effect free (no hardware, no config): it is
imported by the HTTP server for /api/status and by the launcher banner, and
the host tests import it too.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

VERSION = "2.0.0"
BUILD_DATE = "2026-12-30"
