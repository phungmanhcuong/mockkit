"""`@pytest.mark.mockkit(sleep="skip")`: `time.sleep` and `asyncio.sleep` return at once, the clock of the test moves on
instead, and `mockkit.waits` says how long the code would have slept."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from .replace import _is_library, _project_modules
from .spec import MockError

if TYPE_CHECKING:
    from . import Kit

MODES = ("real", "skip")
_SLEEP, _ASYNC_SLEEP = time.sleep, asyncio.sleep
# libraries that wait for the code between two tries. Any other library, a server beside the test too, really waits
_WAITS_FOR_THE_CODE = {"tenacity", "backoff", "retrying", "retry", "stamina", "polling", "polling2", "urllib3"}
_ACTIVE: list[Kit] = []
_LOCK = threading.Lock()


def mode(value: Any, where: str) -> str:
    if value not in MODES:
        raise MockError(f"{where}: {value!r} is not one of {', '.join(MODES)}")
    return str(value)


def _skipping(seconds: Any, depth: int) -> Kit | None:
    """The kit that takes this wait, or None: then it is real. A name that code kept (`from time import sleep`) leads
    here after the test too, and nobody is active then."""
    if not _ACTIVE or not isinstance(seconds, (int, float)) or not seconds >= 0:
        return None  # a wrong number: Python has the right error for it
    asker = sys._getframe(depth)
    library = str(asker.f_globals.get("__name__", "")).split(".")[0]
    if library not in _WAITS_FOR_THE_CODE and _is_library(asker.f_code.co_filename):
        return None
    return _ACTIVE[-1]


def _sleep(seconds: Any, /) -> None:
    kit = _skipping(seconds, 2)
    if kit is None:
        return _SLEEP(seconds)
    kit.waits.append(seconds)
    kit.clock.advance(seconds=seconds)
    return _SLEEP(0)  # a loop that waits for another thread lets it run


def _async_sleep(delay: Any, result: Any = None) -> Any:
    kit = _skipping(delay, 2)
    if kit is None:
        return _ASYNC_SLEEP(delay, result)
    kit.waits.append(delay)
    kit.clock.advance(seconds=delay)
    return _ASYNC_SLEEP(0, result)


def start(kit: Kit) -> None:
    with _LOCK:
        _ACTIVE.append(kit)
        if len(_ACTIVE) == 1:
            _swap({_SLEEP: _sleep, _ASYNC_SLEEP: _async_sleep})


def stop(kit: Kit) -> None:
    with _LOCK:
        if kit in _ACTIVE:
            _ACTIVE.remove(kit)
            if not _ACTIVE:
                _swap({_sleep: _SLEEP, _async_sleep: _ASYNC_SLEEP})


def _swap(names: dict[Any, Any]) -> None:
    for owner in (time, asyncio, *_project_modules()):
        for name, value in list(vars(owner).items()):
            new = next((n for old, n in names.items() if value is old), None)
            if new is not None:
                setattr(owner, name, new)
