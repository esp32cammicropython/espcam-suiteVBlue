"""
Single capture hub: ONE camera capture per tick, shared by every consumer.

Before the hub every consumer ran its own ``await camera.capture()`` loop, so
three browser tabs plus a recording meant four full capture loops competing
for the sensor and the event loop.  ``FrameHub`` runs exactly one loop:

- ``subscribe(interval=None)`` returns a :class:`FrameSubscriber` with its own
  ``asyncio.Queue(1)``.  The first subscriber starts the loop
  (``asyncio.create_task``); when the last one unsubscribes the loop exits and
  a later subscriber starts it again lazily.
- Each tick captures **one** frame and hands the *same* JPEG object to every
  subscriber queue (``put_nowait``).  A subscriber whose queue is full gets
  its oldest frame dropped so it always holds the newest one; the loop never
  blocks on a slow consumer.
- Pacing: the loop sleeps ``max(0.01, min_interval_of_subscribers - elapsed)``
  using ``time.ticks_ms`` / ``ticks_diff``.  ``min_interval`` (default 50 ms)
  is the pace used by subscribers that do not ask for one; the hub runs at the
  fastest pace any subscriber requests.
- A failing ``capture()`` is logged and skipped; one bad frame does not kill
  the hub.

No hardware imports: the module imports on CPython for the host tests.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

try:
    import asyncio
except ImportError:
    import uasyncio as asyncio
import time

from .log import get_logger

log = get_logger("framehub")

try:
    _ticks_ms = time.ticks_ms            # MicroPython
    _ticks_diff = time.ticks_diff
except AttributeError:                   # CPython (tests and PC tools)
    _ticks_ms = lambda: int(time.monotonic() * 1000)
    _ticks_diff = lambda a, b: a - b

# MicroPython's asyncio.Queue raises IndexError when full/empty; CPython
# raises asyncio.QueueFull / QueueEmpty.  Catch whichever exist here.
_QUEUE_ERRORS = (IndexError,)
for _name in ("QueueFull", "QueueEmpty"):
    _exc = getattr(asyncio, _name, None)
    if _exc is not None and _exc not in _QUEUE_ERRORS:
        _QUEUE_ERRORS += (_exc,)


class _FallbackQueue:
    """Minimal asyncio.Queue stand-in for firmware whose asyncio lacks Queue."""

    def __init__(self, maxsize=0):
        self.maxsize = maxsize
        self._items = []

    def qsize(self):
        return len(self._items)

    def empty(self):
        return not self._items

    def full(self):
        return self.maxsize > 0 and len(self._items) >= self.maxsize

    def put_nowait(self, item):
        if self.full():
            raise IndexError("Queue full")
        self._items.append(item)

    def get_nowait(self):
        if not self._items:
            raise IndexError("Queue empty")
        return self._items.pop(0)

    async def get(self):
        while not self._items:
            await asyncio.sleep(0.01)
        return self._items.pop(0)


_Queue = getattr(asyncio, "Queue", _FallbackQueue)


class FrameSubscriber:
    """One consumer of the hub: a queue of size 1 plus a desired interval."""

    def __init__(self, hub, interval=None):
        self.hub = hub
        self.interval = interval
        self.queue = _Queue(1)

    def unsubscribe(self):
        self.hub.unsubscribe(self)

    async def get(self, timeout=2.0):
        """Next frame, or None on timeout (never blocks forever).

        Deliberately polls ``get_nowait()`` instead of wrapping
        ``queue.get()`` in ``asyncio.wait_for``: MicroPython's ``Queue.get``
        waits on a ``ThreadSafeFlag``, and cancelling that from a timeout is
        unreliable on several firmware builds. This version depends on no
        Task/wait_for behaviour at all and adds at most 10 ms latency.
        """
        q = self.queue
        try:
            return q.get_nowait()
        except _QUEUE_ERRORS:
            pass
        deadline = _ticks_ms() + int(timeout * 1000)
        while _ticks_diff(_ticks_ms(), deadline) < 0:
            await asyncio.sleep(0.01)
            try:
                return q.get_nowait()
            except _QUEUE_ERRORS:
                pass
        return None


class FrameHub:
    """One shared capture loop feeding any number of subscribers."""

    def __init__(self, camera, min_interval=0.05):
        self.camera = camera
        self.min_interval = min_interval if min_interval and min_interval > 0 else 0.05
        self._subs = []
        self._task = None
        self._gen = 0            # bumped on every (re)start; guards _task below
        self.frames = 0          # frames captured and fanned out (diagnostics)
        self.errors = 0          # capture() exceptions swallowed

    # -- lifecycle ---------------------------------------------------------
    def subscribe(self, interval=None):
        sub = FrameSubscriber(self, interval)
        self._subs.append(sub)
        if not self.is_running():
            self._gen += 1
            self._task = asyncio.create_task(self._loop(self._gen))
        return sub

    def unsubscribe(self, sub):
        try:
            self._subs.remove(sub)
        except ValueError:
            pass
        # The loop notices an empty subscriber list at its next tick and
        # exits by itself; a later subscribe() restarts it lazily.

    def is_running(self):
        # No Task.done() here: that method is missing on several MicroPython
        # builds, and this is called on every subscribe(). The loop's finally
        # clears _task when it exits, so None means "not running".
        return self._task is not None

    def subscriber_count(self):
        return len(self._subs)

    def stop(self):
        """Cancel the loop (used at shutdown; subscribers are kept)."""
        if self._task is not None:
            self._gen += 1      # the old loop must not clear a newer task
            self._task.cancel()
            self._task = None

    # -- internals ---------------------------------------------------------
    def _min_interval_of_subscribers(self):
        """Fastest pace any subscriber asks for (None -> min_interval)."""
        target = None
        for sub in self._subs:
            eff = sub.interval if (sub.interval and sub.interval > 0) else self.min_interval
            target = eff if target is None else min(target, eff)
        return target if target is not None else self.min_interval

    @staticmethod
    def _offer(sub, jpeg):
        """Put without blocking; on a full queue drop the OLDEST frame."""
        q = sub.queue
        try:
            q.put_nowait(jpeg)
            return
        except _QUEUE_ERRORS:
            pass
        try:
            q.get_nowait()
        except _QUEUE_ERRORS:
            pass
        try:
            q.put_nowait(jpeg)
        except _QUEUE_ERRORS:
            pass

    async def _loop(self, gen):
        log.debug("FrameHub loop started")
        try:
            while self._subs:
                tick = _ticks_ms()
                try:
                    jpeg = await self.camera.capture()
                except asyncio.CancelledError:
                    raise
                except Exception as e:            # one bad frame is not fatal
                    self.errors += 1
                    log.error("FrameHub capture failed: %s", e)
                    await asyncio.sleep(0.1)
                    continue
                if jpeg:
                    self.frames += 1
                    for sub in self._subs:
                        self._offer(sub, jpeg)
                del jpeg
                elapsed = _ticks_diff(_ticks_ms(), tick) / 1000.0
                delay = max(0.01, self._min_interval_of_subscribers() - elapsed)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass
        finally:
            if gen == self._gen:
                self._task = None
            log.debug("FrameHub loop stopped")
