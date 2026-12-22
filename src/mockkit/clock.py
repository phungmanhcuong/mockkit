"""One clock for a test (roadmap 4.1, design H).

`kit.clock` starts at the Unix epoch, so event fields are what they have always been, and moves only when the test
calls `advance()` or `set()`. Event times, S3 sequencers and SQS message delays read it; a test that needs "15
minutes later" advances it instead of sleeping."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from .spec import MockError

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start: datetime = EPOCH) -> None:
        self._now = start
        self._sequence = 0
        self._zero: datetime | None = None if start == EPOCH else start  # where `elapsed` counts from; None: EPOCH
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
        """Move the clock forward; messages whose delay has passed are delivered before this returns."""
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
            when = when.astimezone(timezone.utc)
            if self._zero is None:  # the first set() chooses the date; the time that passed before it stays
                self._zero = when - (self._now - EPOCH)
            self._now = when
        for fn in list(self.listeners):
            fn()
        return self._now

    def elapsed(self) -> float:
        """Seconds the test moved the clock: every `advance()`, and `set()` after the first one, which only chooses
        the date to start from. Added to the real time where that counts (IAM tokens)."""
        return (self._now - (self._zero or EPOCH)).total_seconds()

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
