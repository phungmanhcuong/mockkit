"""Several callers at the same moment: `Kit.together` runs them in threads, `Kit.meet` holds their calls at one point,
so that a race happens in every run and not now and then."""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any
from unittest import mock

import boto3
import boto3.session

from .calllog import Call
from .spec import MockError


class Meeting:
    """The first `count` calls that fit wait for each other, each with its answer ready."""

    def __init__(self, label: str, select: Callable[[], Callable[[Call], bool]], count: int, timeout: float) -> None:
        self.label, self.count, self.timeout = label, count, timeout
        self._select = select
        self._came = 0
        self._all_here = threading.Condition()
        self._problem: str | None = None

    def hold(self, call: Call) -> None:
        if self._came >= self.count or not self._select()(call):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self._problem = f"{self.label}: meet cannot hold a call made in an event loop: the others could never come"
            return
        with self._all_here:
            if self._came >= self.count:
                return
            self._came += 1
            if self._came == self.count:
                self._all_here.notify_all()
            elif not self._all_here.wait_for(lambda: self._came >= self.count, self.timeout):
                self._problem = self._problem or self._short(f" within {self.timeout:g} s")

    def _short(self, when: str) -> str:
        return f"meet: {self._came} of the {self.count} calls to {self.label} came{when}, so they did not meet"

    def problem(self) -> str | None:
        """For the end of the test."""
        return self._problem or (self._short("") if self._came < self.count else None)


@contextmanager
def _one_client_at_a_time() -> Iterator[None]:
    """The threads share boto3's default session, and "Session objects are not thread safe"
    (https://docs.aws.amazon.com/boto3/latest/guide/session.html). Lambdas each have their own: here the threads take
    turns to make a client."""
    turn = threading.RLock()  # `resource` makes a client too

    def in_turn(make: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(make)
        def one(*args: Any, **kwargs: Any) -> Any:
            with turn:
                return make(*args, **kwargs)

        return one

    session = boto3.session.Session
    with (
        mock.patch.object(session, "client", in_turn(session.client)),
        mock.patch.object(session, "resource", in_turn(session.resource)),
        mock.patch.object(boto3, "_get_default_session", in_turn(boto3._get_default_session)),
    ):
        yield


def together(calls: tuple[Any, ...], timeout: float, role: Callable[[], AbstractContextManager[None]]) -> list[Any]:
    """See `Kit.together`."""
    if calls and isinstance(calls[0], int) and not isinstance(calls[0], bool):
        if len(calls) != 2 or not callable(calls[1]):
            raise TypeError("together(10, fn) calls fn(0) to fn(9); together(a, b, ...) calls each function once")
        run: list[Callable[[], Any]] = [functools.partial(calls[1], n) for n in range(calls[0])]
    else:
        run = list(calls)
    if len(run) < 2 or not all(callable(c) for c in run):
        raise TypeError("together needs two callers or more: together(10, fn) or together(a, b, ...)")
    values: list[Any] = [None] * len(run)
    errors: dict[int, BaseException] = {}
    start = threading.Barrier(len(run))

    def one(n: int) -> None:
        start.wait()
        try:
            with role():
                values[n] = run[n]()
        except BaseException as e:  # also pytest.fail(): raised again in the test's own thread
            errors[n] = e

    threads = [threading.Thread(target=one, args=(n,), name=f"together-{n}", daemon=True) for n in range(len(run))]
    with _one_client_at_a_time():
        for t in threads:
            t.start()
        end = time.monotonic() + timeout
        for t in threads:
            t.join(max(0.0, end - time.monotonic()))
    still = [n for n, t in enumerate(threads) if t.is_alive()]
    if still:
        raise MockError(f"together: caller(s) {still} still run after {timeout:g} s: do they wait for each other?")
    if errors:
        first, *others = sorted(errors)
        error: Any = errors[first]
        if hasattr(error, "add_note"):  # Python 3.11 and later
            error.add_note(f"[mockkit] raised by caller {first} of together")
            for n in others:
                error.add_note(f"[mockkit] caller {n} raised {type(errors[n]).__name__}: {errors[n]}")
        raise error
    return values
