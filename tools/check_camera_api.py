"""
Check what camera APIs are available in the flashed firmware.

Run on the device (REPL or mpremote):
    import check_camera_api

Prints which camera/acamera modules exist and what methods the Camera
class exposes, so mismatches between the suite and the firmware are easy
to diagnose.
"""

print("=== Camera API Diagnostic ===\n")

# Check sync camera module
try:
    from camera import Camera as SyncCamera, FrameSize, PixelFormat, GrabMode
    print("OK: Sync 'camera' module available")
    print("  - FrameSize: %s" % [x for x in dir(FrameSize) if not x.startswith("_")])
    print("  - PixelFormat: %s" % [x for x in dir(PixelFormat) if not x.startswith("_")])
    print("  - GrabMode: %s" % [x for x in dir(GrabMode) if not x.startswith("_")])

    try:
        import inspect
        sig = inspect.signature(SyncCamera.__init__)
        print("  - SyncCamera.__init__ signature: %s" % sig)
    except Exception:
        print("  - Could not get signature (inspect not available)")

except ImportError as e:
    print("MISSING: Sync 'camera' module NOT available: %s" % e)

print()

# Check async camera module
try:
    from acamera import Camera as AsyncCamera
    print("OK: Async 'acamera' module available")

    try:
        import inspect
        sig = inspect.signature(AsyncCamera.__init__)
        print("  - AsyncCamera.__init__ signature: %s" % sig)
    except Exception:
        print("  - Could not get signature (inspect not available)")

    print("  - Methods: %s" % [m for m in dir(AsyncCamera)
                                 if not m.startswith("_")])

except ImportError as e:
    print("MISSING: Async 'acamera' module NOT available: %s" % e)

print()
print("=== Diagnostic Complete ===")
