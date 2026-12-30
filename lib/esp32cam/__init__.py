"""
ESP32-CAM Suite - MicroPython library for ESP32-CAM boards.

Copyright (C) 2026 ESP32-CAM Suite Contributors

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""

from .config import Config
from .log import get_logger
from .version import VERSION as __version__, BUILD_DATE as __build_date__

__license__ = "GPL-3.0-or-later"
__all__ = ["Config", "get_logger", "__version__", "__build_date__", "__license__"]
