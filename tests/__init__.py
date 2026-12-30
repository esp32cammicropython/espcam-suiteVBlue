"""
Host test suite for the ESP32-CAM Async Suite.

These tests run on CPython (no MicroPython required) and are executed by
CI (.github/workflows/static-tests.yml) via:
    python -m unittest discover -s tests -v

Device-only modules (network / machine imports at module scope) are
AST-parsed but never imported; firmware-dependent modules import cleanly
thanks to guarded imports.
"""

import os
import sys

# Make the on-device packages importable from the host
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_ROOT, "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
