"""Quality mapping: config values pass through, legacy values convert."""

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_ROOT, "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import esp32cam.camera as camera  # noqa: E402


class TestMapQuality(unittest.TestCase):
    """Legacy 1-63 (lower = better) -> 0-100 (higher = better)."""

    def test_endpoints(self):
        self.assertEqual(camera.map_quality(1), 100)
        self.assertEqual(camera.map_quality(63), 0)

    def test_known_value(self):
        # 100 - (11/62 * 100) = 82 (int)
        self.assertEqual(camera.map_quality(12), 82)

    def test_none_default(self):
        self.assertEqual(camera.map_quality(None), 85)

    def test_clamped(self):
        self.assertEqual(camera.map_quality(-5), 100)
        self.assertEqual(camera.map_quality(1000), 0)


class TestResolveQuality(unittest.TestCase):
    """The v2 bug: an 0-100 config value of 85 was mapped to 0."""

    def test_new_scale_passes_through(self):
        for q in (0, 50, 85, 100):
            self.assertEqual(camera.resolve_quality(q), q)

    def test_none_default(self):
        self.assertEqual(camera.resolve_quality(None), 85)

    def test_legacy_wins_and_converts(self):
        self.assertEqual(camera.resolve_quality(85, legacy_quality=12), 82)
        self.assertEqual(camera.resolve_quality(None, legacy_quality=1), 100)
        self.assertEqual(camera.resolve_quality(None, legacy_quality=63), 0)

    def test_out_of_range_clamped(self):
        self.assertEqual(camera.resolve_quality(150), 100)
        self.assertEqual(camera.resolve_quality(-3), 0)


class TestDriverDefaults(unittest.TestCase):
    def test_upstream_default_is_85(self):
        # cnadler86's Camera constructor defaults to jpeg_quality=85
        self.assertEqual(camera.resolve_quality(None), 85)


if __name__ == "__main__":
    unittest.main()
