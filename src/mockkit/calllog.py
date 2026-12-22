"""One numbered list of the AWS and HTTP calls of a test, and the checks on it: verify (how often) and in_order.

Ideas from Mockito: verify(mock).f() means exactly once; timeout() passes as soon as the calls are there;
after() waits the whole time, so it can prove "never" or "not more than". in_order takes calls, and a target that
matches several calls must be narrowed down, so it cannot pass by pairing with a convenient later call."""

from __future__ import annotations

import difflib
import itertools
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .spec import MockError

HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
TARGET = re.compile(r"(?P<method>[A-Za-z]+) (?P<path>\S+)|(?P<service>[\w-]+)\.(?P<op>[A-Za-z0-9]+)")


@dataclass(eq=False)
class Call:
    """One AWS or HTTP call: its number in the test, "dynamodb.PutItem" or "POST /v1/refunds", the stub that
    answered it (its name, or file#index; None when none did) and the request as the stubs saw it."""

    seq: int
    kind: str
    target: str
    request: Any
    stub: str | None = None
    thread: str = field(default_factory=lambda: threading.current_thread().name)
    done: bool = False  # True once mockkit knows which stub answered (or that none did)
    attempt: int = 1  # 2, 3, ... for the SDK's own retries of one call
    waited: float = 0.0  # seconds the SDK would have slept before this attempt, all its retries together (none slept)

    def __repr__(self) -> str:
        if not self.done:
            return f"#{self.seq} {self.target} (in flight)"
        return f"#{self.seq} {self.target}" + (f" ({self.stub})" if self.stub else "")


class CallLog:
    def __init__(self) -> None:
        self._calls: list[Call] = []
        self._cond = threading.Condition(threading.Lock())
        self._seq = itertools.count(1)
        self.rev = 0  # goes up on every new call and every answered call

    def add(self, kind: str, target: str, request: Any, attempt: int = 1, waited: float = 0.0) -> Call:
        with self._cond:  # number and list in one step, so the order of numbers is the order of the list
            call = Call(next(self._seq), kind, target, request, attempt=attempt, waited=waited)
            self._calls.append(call)
            self.rev += 1
            self._cond.notify_all()
            return call

    def answered(self, call: Call, stub: str | None) -> None:
        """The stub that answered (None: no stub did). Only answered calls count in verify."""
        with self._cond:
            call.stub = stub
            call.done = True
            self.rev += 1
            self._cond.notify_all()  # a verify(..., timeout=...) may be waiting for exactly this

    def wait_for_more(self, seen: int, timeout: float) -> None:
        """Wait until something changed since `rev` was `seen` (a new call, or a call answered), or the time is up."""
        with self._cond:
            self._cond.wait_for(lambda: self.rev > seen, max(0.0, timeout))

    @property
    def calls(self) -> list[Call]:
        with self._cond:
            return list(self._calls)

    def _listing(self) -> str:
        """The calls as text, read while the lock is held (call by call they may still change)."""
        return ", ".join(map(repr, self._calls))

    def settled_calls(self, fits: Callable[[Call], bool], timeout: float) -> list[Call]:
        """Wait until no call that `fits` is still being answered, then return the answered calls, in one go."""
        with self._cond:
            if not self._cond.wait_for(lambda: not any(not c.done and fits(c) for c in self._calls), timeout):
                stuck = ", ".join(repr(c) for c in self._calls if not c.done and fits(c))
                raise MockError(f"in_order: {stuck} still being answered after {timeout:g} s")
            return [c for c in self._calls if c.done]

    def summary(self) -> str:
        return ", ".join(map(repr, self.calls)) or "none"

    # -- verify -------------------------------------------------------------------------------------------------
    def verify(
        self,
        select: Callable[[], Callable[[Call], bool]],
        label: str,
        times: int | None,
        at_least: int | None,
        at_most: int | None,
        timeout: float | None,
        after: float | None,
        near: Callable[[list[Call]], str],
        pending: Callable[[], Callable[[Call], bool]] | None = None,
    ) -> list[Call]:
        counts = (("times", times), ("at_least", at_least), ("at_most", at_most))
        for key, n in counts:
            if n is not None and (isinstance(n, bool) or not isinstance(n, int) or n < 0):
                raise MockError(f"{label}: {key} must be a whole number of calls, 0 or more; got {n!r}")
        for key, secs in (("timeout", timeout), ("after", after)):
            bad = isinstance(secs, bool) or not isinstance(secs, (int, float)) or not math.isfinite(secs) or secs < 0
            if secs is not None and bad:
                raise MockError(f"{label}: {key} must be a number of seconds, 0 or more; got {secs!r}")
        given = [k for k, v in counts if v is not None]
        if len(given) > 1:
            raise MockError(f"{label}: give one of times, at_least, at_most (got {', '.join(given)})")
        if not given:
            times = 1  # Mockito: verify(mock).f() is verify(mock, times(1)).f()
        lo = times if times is not None else (at_least or 0)
        hi = times if times is not None else at_most
        if timeout is not None and lo == 0:
            raise MockError(
                f"{label}: timeout= has nothing to wait for when no call is needed (times=0, at_most); it stops "
                f"waiting at once, so it cannot prove 'no call' or 'at most'; use after= (waits the whole time)"
            )

        def found() -> list[Call]:
            fits = select()  # once per look at the list: remembered values are read once, not per call
            return [c for c in self._calls if c.done and fits(c)]  # a call still being answered does not count yet

        waited = ""
        reached = True
        got: list[Call] = []
        everything: list[Call] = []
        listing = ""

        def enough() -> bool:  # one look: the count it saw is the count used
            nonlocal got
            got = found()
            return len(got) >= lo

        def settled() -> bool:  # no call that could count is still being answered
            fits = (pending or select)()
            return not any(not c.done and fits(c) for c in self._calls)

        if timeout is not None:  # until the count is reached (Mockito's timeout)
            with self._cond:
                reached = self._cond.wait_for(enough, timeout)
                if not reached:
                    everything, listing = list(self._calls), self._listing()
            if not reached:
                waited = f" (waited {timeout:g} s)"
        if after is not None and reached:  # then the whole time, so a late extra call is counted too (Mockito's after)
            time.sleep(after)
            waited = (
                f" (waited up to {timeout:g} s, then {after:g} s)" if timeout is not None else f" (after {after:g} s)"
            )
        if reached:
            with self._cond:
                if hi is not None and not self._cond.wait_for(settled, 5.0):
                    # 'never' and 'at most' must also count a call still being answered; one stuck that long fails
                    raise MockError(f"{label}: a matching call was still being answered after 5 s")
                if hi is not None or timeout is None or after is not None:
                    got = found()
                everything, listing = list(self._calls), self._listing()
        if len(got) >= lo and (hi is None or len(got) <= hi):
            return got
        if lo == hi:
            want = "no call" if lo == 0 else f"exactly {lo} call{'s' * (lo != 1)}"
        elif hi is None:
            want = f"at least {lo} call{'s' * (lo != 1)}"
        else:
            want = f"at most {hi} call{'s' * (hi != 1)}"
        seqs = f" ({', '.join(f'#{c.seq}' for c in got)})" if got else ""
        text = f"{label}: wanted {want}, got {len(got)}{seqs}{waited}"
        text += f"\n  calls: {listing or 'none'}"
        hint = near(everything) if len(got) < lo else ""  # too many calls: the extra ones are the story
        return self._fail(text + (f"\n{hint}" if hint else ""))

    @staticmethod
    def _fail(text: str) -> list[Call]:
        raise MockError(text)

    # -- in_order -----------------------------------------------------------------------------------------------
    def in_order(self, picked: list[tuple[str, list[Call]]], snapshot: list[Call] | None = None) -> None:
        summary = (", ".join(map(repr, snapshot)) or "none") if snapshot is not None else self.summary()
        chosen: list[tuple[str, Call]] = []
        seen: set[int] = set()
        for label, calls in picked:
            if not calls:
                raise MockError(f"not in order: {label} was never called\n  calls: {summary}")
            if len(calls) > 1:
                raise MockError(
                    f"{label} was called {len(calls)} times ({', '.join(f'#{c.seq}' for c in calls)}); pass the call "
                    f"you mean, e.g. mockkit.verify({label!r}, times={len(calls)})[0], or narrow it with match=\n"
                    f"  calls: {summary}"
                )
            if calls[0].seq in seen:
                raise MockError(f"not in order: {calls[0]!r} is named twice; one call cannot be two steps")
            seen.add(calls[0].seq)
            chosen.append((label, calls[0]))
        for (la, a), (lb, b) in itertools.pairwise(chosen):
            if b.seq < a.seq:
                raise MockError(f"not in order: {la} (#{a.seq}) came after {lb} (#{b.seq})\n  calls: {summary}")


# -- targets ------------------------------------------------------------------------------------------------------
def parse_target(target: str) -> tuple[str, str, Any]:
    """ "dynamodb.PutItem" -> ("aws", "dynamodb.PutItem", None); "post /v1/refunds/{id}" -> ("http",
    "POST /v1/refunds/{id}", path regex). Unknown services and operations fail here, so a typo cannot make
    times=0 pass."""
    m = TARGET.fullmatch(target.strip()) if isinstance(target, str) else None
    if m is None:
        raise MockError(f"{target!r}: a target is 'service.Operation' or 'METHOD /path', e.g. 'dynamodb.PutItem'")
    if m.group("method"):
        method, path = m.group("method").upper(), m.group("path")
        if not path.startswith("/"):
            raise MockError(f"{target!r}: a path starts with /, e.g. 'POST /v1/refunds'")
        if method not in HTTP_METHODS:
            raise MockError(f"{target!r}: unknown HTTP method {method!r}; use one of {', '.join(sorted(HTTP_METHODS))}")
        if "#" in path:
            raise MockError(f"{target!r}: a target has no # part")
        if "?" in path:
            raise MockError(f"{target!r}: a target has no query string; use match={{'query': {{...}}}}")
        from .http import path_regex

        return "http", f"{method} {path}", path_regex(path)
    from .aws import service_model

    service, op = m.group("service"), m.group("op")
    names = service_model(service).operation_names
    if op not in names:
        close = difflib.get_close_matches(op, names, n=3)
        hint = f"; did you mean {close}?" if close else ""
        raise MockError(f"{target!r}: {service} has no operation {op!r}{hint}")
    return "aws", f"{service}.{op}", None
