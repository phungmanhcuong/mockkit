"""One clock for a test (roadmap 4.1, design H).

`kit.clock` starts at the Unix epoch, so event fields are what they have always been, and moves only when the test
calls `advance()` or `set()`. Event times, S3 sequencers and SQS message delays read it; a test that needs "15
minutes later" advances it instead of sleeping. `with kit.clock.frozen():` shows the same time to the code under test,
through time-machine or freezegun."""

from __future__ import annotations

import importlib
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from .spec import MockError

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


LIBRARIES = ("time_machine", "freezegun")


def _freezer(using: str | None, now: datetime) -> Any:
    """The library's object that freezes time at `now`: both have `start()`, which gives an object with
    `move_to(time)`, and `stop()` (https://time-machine.readthedocs.io/en/latest/usage.html,
    https://github.com/spulec/freezegun#readme)."""
    if using is not None and using not in LIBRARIES:
        raise MockError(f"clock.frozen(using={using!r}): use one of {', '.join(LIBRARIES)}")
    for name in LIBRARIES if using is None else (using,):
        try:
            library = importlib.import_module(name)
        except ImportError:
            continue
        return library.travel(now, tick=False) if name == "time_machine" else library.freeze_time(now)
    missing = f"{using} is not installed" if using else "neither time-machine nor freezegun is installed"
    raise MockError(f"clock.frozen: {missing}; install time-machine or freezegun in the test environment")


class Clock:
    def __init__(self, start: datetime = EPOCH) -> None:
        self._now = start
        self._sequence = 0
        self._lock = threading.Lock()
        self.listeners: list[
            Callable[[], None]
        ] = []  # called after the time moved (the flow releases delayed messages)

    def now(self) -> datetime:
        return self._now

    def timestamp(self) -> float:
        """Seconds since the epoch."""
        return self._now.timestamp()

    def millis(self) -> int:
        return int(self._now.timestamp() * 1000)

    def advance(self, *, seconds: float = 0, minutes: float = 0, hours: float = 0, days: float = 0) -> datetime:
        """Move the clock forward; messages whose delay has passed are delivered before this returns (moved inside a
        handler: when that handler is done)."""
        delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
        if delta < timedelta(0):
            raise MockError("clock.advance cannot go backwards; use clock.set(...) to start again from another time")
        with self._lock:
            self._now += delta
        for fn in list(self.listeners):
            fn()
        return self._now

    def set(self, when: datetime) -> datetime:
        """Put the clock at a time (it needs a timezone)."""
        if when.tzinfo is None:
            raise MockError(
                "clock.set needs a datetime with a timezone, e.g. datetime(2026, 12, 20, tzinfo=timezone.utc)"
            )
        with self._lock:
            self._now = when.astimezone(timezone.utc)
        for fn in list(self.listeners):
            fn()
        return self._now

    @contextmanager
    def frozen(self, using: str | None = None) -> Iterator[Clock]:
        """The code under test sees this clock too: `datetime.now()`, `time.time()` and the like stand still at its
        time and move with it. Needs time-machine or freezegun (the first one installed, or the one named in `using`);
        neither comes with mockkit. `time.sleep` still sleeps."""
        freezer = _freezer(using, self._now)
        moving = freezer.start()

        def follow() -> None:
            moving.move_to(self._now)

        self.listeners.insert(0, follow)  # before the flow hands over messages, so their handlers see the new time
        try:
            yield self
        finally:
            self.listeners.remove(follow)
            freezer.stop()

    def sequence(self) -> int:
        """0, 1, 2, ...: one number per event that needs a rising identifier (S3 sequencers)."""
        with self._lock:
            n, self._sequence = self._sequence, self._sequence + 1
        return n

    def iso(self, *, millis: bool = True) -> str:
        """UTC text as AWS events write it: 2026-12-20T12:00:05.250Z, or without the milliseconds."""
        t = self._now.astimezone(timezone.utc)
        base = t.strftime("%Y-%m-%dT%H:%M:%S")
        return f"{base}.{t.microsecond // 1000:03d}Z" if millis else f"{base}Z"
