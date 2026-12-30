"""
FrameHub: one capture per tick shared by every subscriber (CPython asyncio).

Run from the repo root:  python -m unittest tests.test_framehub -v
"""
import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))

from esp32cam.framehub import FrameHub  # noqa: E402
from esp32cam.log import ERROR, get_logger  # noqa: E402

# the error-path test intentionally makes capture() raise; keep the output quiet
get_logger("framehub").set_level(ERROR)


class FakeCamera:
    """Returns b"frame-<n>" and remembers the id() of every object handed out."""

    def __init__(self, fail_every=0, none_every=0):
        self.captures = 0
        self.produced = {}        # n -> id() of the bytes object returned
        self.fail_every = fail_every
        self.none_every = none_every

    async def capture(self):
        self.captures += 1
        n = self.captures
        if self.fail_every and n % self.fail_every == 0:
            raise RuntimeError("simulated capture failure")
        if self.none_every and n % self.none_every == 0:
            return None
        frame = b"frame-%d" % n
        self.produced[n] = id(frame)
        return frame


async def _reader(sub, out):
    while True:
        out.append(await sub.queue.get())


def _frame_no(frame):
    return int(frame.split(b"-", 1)[1])


class TestFrameHub(unittest.IsolatedAsyncioTestCase):
    async def _run(self, seconds, *coro_factories):
        tasks = [asyncio.create_task(c()) for c in coro_factories]
        await asyncio.sleep(seconds)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _drain(self, sub):
        """Read whatever is queued without waiting."""
        out = []
        while True:
            try:
                out.append(sub.queue.get_nowait())
            except (IndexError, asyncio.QueueEmpty):
                return out

    async def test_one_capture_per_tick_not_per_subscriber(self):
        cam = FakeCamera()
        hub = FrameHub(cam, min_interval=0.01)
        subs = [hub.subscribe(0.01) for _ in range(3)]
        outs = [[], [], []]
        await self._run(0.3, *(lambda s=subs[i], o=outs[i]: _reader(s, o)
                               for i in range(3)))
        # ~30 ticks at 10 ms; three separate capture loops would show ~90.
        self.assertGreater(cam.captures, 5)
        self.assertLess(cam.captures, 60, "one capture per tick, not one per subscriber")
        for out in outs:
            self.assertGreaterEqual(len(out), cam.captures - 3)
        for sub in subs:
            hub.unsubscribe(sub)

    async def test_all_subscribers_receive_the_identical_object(self):
        cam = FakeCamera()
        hub = FrameHub(cam, min_interval=0.01)
        subs = [hub.subscribe(0.01) for _ in range(3)]
        outs = [[], [], []]
        await self._run(0.3, *(lambda s=subs[i], o=outs[i]: _reader(s, o)
                               for i in range(3)))
        for out in outs:
            self.assertGreater(len(out), 3)
            for frame in out:
                # the very object the camera produced: fanned out, not copied
                self.assertEqual(id(frame), cam.produced[_frame_no(frame)])
        # every subscriber saw (almost) the same frame numbers
        sets = [set(_frame_no(f) for f in out) for out in outs]
        for other in sets[1:]:
            self.assertGreaterEqual(len(sets[0] & other), 0.8 * len(sets[0]))
        for sub in subs:
            hub.unsubscribe(sub)

    async def test_slow_subscriber_never_blocks_and_queue_stays_bounded(self):
        cam = FakeCamera()
        hub = FrameHub(cam, min_interval=0.01)
        slow = hub.subscribe(0.01)          # never reads
        fast1, fast2 = hub.subscribe(0.01), hub.subscribe(0.01)
        out1, out2 = [], []
        await self._run(0.3, lambda: _reader(fast1, out1), lambda: _reader(fast2, out2))
        self.assertEqual(slow.queue.qsize(), 1, "queue never exceeds maxsize")
        self.assertEqual(len(await self._drain(slow)), 1)
        self.assertGreater(len(out1), 5)
        self.assertGreater(len(out2), 5)
        self.assertLess(cam.captures, 60)
        for sub in (slow, fast1, fast2):
            hub.unsubscribe(sub)

    async def test_hub_stops_after_last_unsubscribe_and_restarts(self):
        cam = FakeCamera()
        hub = FrameHub(cam, min_interval=0.01)
        self.assertFalse(hub.is_running())
        sub = hub.subscribe(0.01)
        self.assertTrue(hub.is_running())
        self.assertEqual(hub.subscriber_count(), 1)
        await asyncio.sleep(0.05)
        self.assertGreater(cam.captures, 0)
        hub.unsubscribe(sub)
        await asyncio.sleep(0.1)            # loop wakes from its 10 ms sleep and exits
        self.assertFalse(hub.is_running())
        self.assertEqual(hub.subscriber_count(), 0)
        before = cam.captures
        await asyncio.sleep(0.05)
        self.assertEqual(cam.captures, before, "no captures while nobody is subscribed")
        # lazy restart
        sub2 = hub.subscribe(0.01)
        await asyncio.sleep(0.05)
        self.assertTrue(hub.is_running())
        self.assertGreater(cam.captures, before)
        hub.unsubscribe(sub2)
        await asyncio.sleep(0.1)
        self.assertFalse(hub.is_running())

    async def test_subscriber_interval_sets_the_pace(self):
        cam = FakeCamera()
        hub = FrameHub(cam, min_interval=0.01)
        sub = hub.subscribe(0.05)           # 20 fps requested
        await asyncio.sleep(0.3)
        hub.unsubscribe(sub)
        await asyncio.sleep(0.1)
        # 0.3 s / 50 ms = 6 ticks; a 10 ms pace would give ~30
        self.assertLessEqual(cam.captures, 10)
        self.assertGreaterEqual(cam.captures, 2)

    async def test_capture_errors_and_none_frames_do_not_kill_the_hub(self):
        cam = FakeCamera(fail_every=2, none_every=5)
        hub = FrameHub(cam, min_interval=0.01)
        sub = hub.subscribe(0.01)
        out = []
        # every failed capture costs the hub a 100 ms back-off, so 0.5 s
        # yields only a handful of good frames
        await self._run(0.5, lambda: _reader(sub, out))
        self.assertGreater(cam.captures, 5)
        self.assertGreaterEqual(hub.errors, 3)
        self.assertGreaterEqual(len(out), 2)
        for frame in out:
            n = _frame_no(frame)
            self.assertNotEqual(n % 2, 0)
            self.assertNotEqual(n % 5, 0)
        self.assertTrue(hub.is_running())
        hub.unsubscribe(sub)

    async def test_get_helper_times_out_instead_of_hanging(self):
        import time
        cam = FakeCamera()
        hub = FrameHub(cam, min_interval=0.01)
        sub = hub.subscribe(0.01)
        out = []
        await self._run(0.05, lambda: _reader(sub, out))
        self.assertGreater(len(out), 0)
        hub.unsubscribe(sub)
        await asyncio.sleep(0.05)
        await self._drain(sub)                 # drop the frame the reader never took
        # nobody is producing now: get() must return None after the timeout
        t0 = time.monotonic()
        self.assertIsNone(await sub.get(timeout=0.05))
        self.assertLess(time.monotonic() - t0, 1.0)


if __name__ == "__main__":
    unittest.main()
