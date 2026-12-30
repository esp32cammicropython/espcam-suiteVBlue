"""
NTP Time Synchronization for ESP32-CAM.

Syncs the RTC with an NTP server and ACTUALLY applies a timezone offset
(the previous version computed the offset and then told the user to
"apply it in your head"; filenames therefore carried UTC timestamps).

Implementation notes:
- ntptime.settime() sets the RTC to UTC (epoch-based).
- A fractional offset (e.g. 5.5 for India, -6 for US Central) is converted
  to seconds and applied by setting the RTC to UTC + offset, so
  time.localtime() and every timestamp afterwards are local time.
- Different MicroPython ports use different RTC.datetime() tuple layouts;
  the candidate layout is verified by reading the time back, and a port
  that rejects the write leaves the clock in UTC with a warning.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import time
from .log import get_logger

log = get_logger("ntp")


def _set_rtc_local(year, month, day, hour, minute, second):
    """
    Set the RTC to the given wall-clock time, coping with the two known
    RTC.datetime() tuple layouts. Returns True when the read-back matches.
    """
    import machine
    rtc = machine.RTC()
    candidates = (
        # layout A: (year, month, day, weekday, hour, minute, second, subsec)
        (year, month, day, 0, hour, minute, second, 0),
        # layout B: (year, month, day, hour, minute, second, microsec, tz)
        (year, month, day, hour, minute, second, 0, 0),
    )
    for t in candidates:
        try:
            rtc.datetime(t)
            if time.localtime()[:6] == (year, month, day, hour, minute, second):
                return True
        except Exception:
            continue
    return False


def sync_time(server="pool.ntp.org", timezone_offset=0, retries=3):
    """
    Synchronize the system clock with an NTP server and apply the timezone.

    Args:
        server: NTP server address.
        timezone_offset: Hours to add to UTC (e.g. -6 for US Central,
            1 for CET, 5.5 for India). Fractions are supported.
        retries: Number of attempts to sync.

    Returns:
        True if the clock was synced (with or without the offset applied).
    """
    try:
        import ntptime
    except ImportError:
        log.error("ntptime module not available in this firmware")
        return False

    ntptime.host = server

    for attempt in range(1, retries + 1):
        try:
            log.info("Syncing time with %s (attempt %d)...", server, attempt)
            ntptime.settime()

            try:
                offset_seconds = int(round(float(timezone_offset) * 3600))
            except (TypeError, ValueError):
                offset_seconds = 0

            if offset_seconds:
                try:
                    # localtime(seconds) converts an epoch to a struct_time,
                    # so adding the offset before the conversion handles day,
                    # month and year rollover correctly.
                    local = time.localtime(time.time() + offset_seconds)
                    ok = _set_rtc_local(local[0], local[1], local[2],
                                        local[3], local[4], local[5])
                    if ok:
                        log.info("Time synced: %04d-%02d-%02d %02d:%02d:%02d "
                                 "local (UTC%+g h)", local[0], local[1],
                                 local[2], local[3], local[4], local[5],
                                 timezone_offset)
                    else:
                        log.warning("Time synced to UTC, but this port "
                                    "rejected the RTC offset write; "
                                    "timestamps will be UTC")
                    return True
                except Exception as e:
                    log.warning("Applying the timezone offset failed: %s "
                                "(clock left in UTC)", e)
                    return True

            log.info("Time synced (UTC): %04d-%02d-%02d %02d:%02d:%02d",
                     *time.localtime()[:6])
            return True

        except Exception as e:
            log.warning("NTP sync attempt %d failed: %s", attempt, e)
            time.sleep(1)

    log.error("NTP sync failed after %d retries", retries)
    return False
