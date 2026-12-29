"""`mockkit.replace("payment.charge", returns="ok")`: a Python function of the project gives way for one test.

What pytest's monkeypatch does not see is checked here: the arguments fit the real function, the replacement is used, a
module that did `from payment import charge` gets it too, and the calls stand in the same list as those to AWS and HTTP.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .spec import MockError
from .weak import _installed

if TYPE_CHECKING:
    from .calllog import Call, CallLog

INSTEAD = {
    "boto3": "a stub answers calls to AWS: mockkit.stub(...)",
    "botocore": "a stub answers calls to AWS: mockkit.stub(...)",
    "aiobotocore": "a stub answers calls to AWS: mockkit.stub(...)",
    "time.sleep": 'nobody waits with @pytest.mark.mockkit(sleep="skip")',
    "asyncio.sleep": 'nobody waits with @pytest.mark.mockkit(sleep="skip")',
    "time": "the clock of the test does this: with mockkit.clock.frozen():",
    "datetime": "the clock of the test does this: with mockkit.clock.frozen():",
}


class Replacement:
    """One replaced function. `original` is the real one, for a `runs` that calls it; `calls` are the calls so far."""

    def __init__(
        self,
        target: str,
        log: CallLog,
        src: str,
        *,
        returns: Any = None,
        raises: BaseException | type[BaseException] | None = None,
        runs: Callable[..., Any] | None = None,
        times: int | None = None,
        lenient: bool = False,
    ) -> None:
        self.target, self.src, self.lenient = target, src, lenient
        self._returns, self._raises, self._runs, self._times = returns, raises, runs, times
        self._log, self._lock, self._on, self._used = log, threading.Lock(), True, 0
        self.calls: list[Call] = []
        self.owner, self.name = _owner(target, src)
        kept = inspect.getattr_static(self.owner, self.name)
        self.original = getattr(self.owner, self.name)
        plain = kept.__func__ if isinstance(kept, (staticmethod, classmethod)) else kept
        if not callable(plain):
            raise MockError(f"{src}: {target} is no function but {self.original!r}; use pytest's monkeypatch.setattr")
        # a method is looked at with `self`: that is how it is called through its class
        self._bound_first = inspect.isclass(self.owner) and not isinstance(kept, staticmethod)
        self._real, self._signature = plain, _signature(plain)
        fake = self._fake()
        new = type(kept)(fake) if isinstance(kept, (staticmethod, classmethod)) else fake
        self._undo: list[tuple[Any, str, Any, bool]] = []
        self._put(self.owner, self.name, new, kept)
        if not inspect.isclass(self.owner):
            for module in _project_modules():  # `from payment import charge` made a copy of the name
                for name, value in list(vars(module).items()):
                    if value is self.original and not (module is self.owner and name == self.name):
                        self._put(module, name, new, value)

    def _put(self, owner: Any, name: str, new: Any, kept: Any) -> None:
        self._undo.append((owner, name, kept, name in vars(owner)))  # an inherited method: the class had none itself
        setattr(owner, name, new)

    def stop(self) -> None:
        """The real function is back. A reference that something kept leads there too."""
        self._on = False
        for owner, name, kept, own in reversed(self._undo):
            if own:
                setattr(owner, name, kept)
            else:
                delattr(owner, name)
        self._undo = []

    def _fake(self) -> Callable[..., Any]:
        real = self._real
        if inspect.iscoroutinefunction(real):

            async def later(*args: Any, **kwargs: Any) -> Any:
                if not self._takes():
                    return await real(*args, **kwargs)
                got = self._answer(args, kwargs)
                return await got if inspect.isawaitable(got) else got

            return functools.wraps(real)(later)

        def now(*args: Any, **kwargs: Any) -> Any:
            return self._answer(args, kwargs) if self._takes() else real(*args, **kwargs)

        try:
            return functools.wraps(real)(now)
        except (AttributeError, TypeError):  # a callable object without a name
            return now

    def _takes(self) -> bool:
        with self._lock:
            if not self._on or (self._times is not None and self._used >= self._times):
                return False
            self._used += 1
            return True

    def _answer(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        given = self._arguments(args, kwargs)
        call = self._log.add("python", self.target, given)
        self._log.answered(call, self.src)
        self.calls.append(call)
        if self._raises is not None:
            raise self._raises
        return self._runs(*args, **kwargs) if self._runs is not None else self._returns

    def _arguments(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        """The arguments by name. A call that the real function would not take is refused as Python does it."""
        if self._signature is None:
            return {**{str(i): a for i, a in enumerate(args)}, **kwargs}
        try:
            bound = self._signature.bind(*args, **kwargs)
        except TypeError as e:
            raise TypeError(f"{self.target}() {e} (the real function is {self.target}{self._signature})") from None
        found = dict(bound.arguments)
        if self._bound_first and found:
            del found[next(iter(found))]
        return found

    @property
    def unused(self) -> bool:
        return self._used == 0 and not self.lenient


def _signature(fn: Any) -> inspect.Signature | None:
    try:
        return inspect.signature(fn)
    except (TypeError, ValueError):  # some functions written in C
        return None


def _owner(target: str, src: str) -> tuple[Any, str]:
    """ "shop.Cart.total" -> the class Cart of the module shop, and "total"."""
    parts = target.split(".") if isinstance(target, str) else []
    if len(parts) < 2 or not all(p.isidentifier() for p in parts):
        raise MockError(
            f"{src}: replace takes the name of a function with its module, 'payment.charge'; got {target!r}"
        )
    for name in (target, parts[0]):
        if name in INSTEAD:
            raise MockError(f"{src}: {target} is not replaced; {INSTEAD[name]}")
    for n in range(len(parts) - 1, 0, -1):
        module = ".".join(parts[:n])
        try:
            owner: Any = importlib.import_module(module)
        except ModuleNotFoundError as e:
            if e.name is not None and (module == e.name or module.startswith(e.name + ".")):
                continue
            raise  # the module is there, and something that it imports is not
        for name in parts[n:-1]:
            if not hasattr(owner, name):
                raise MockError(f"{src}: {module} has no {name!r}{_close(name, owner)}")
            owner = getattr(owner, name)
        if not hasattr(owner, parts[-1]):
            raise MockError(f"{src}: {'.'.join(parts[:-1])} has no {parts[-1]!r}{_close(parts[-1], owner)}")
        return owner, parts[-1]
    raise MockError(f"{src}: no module {parts[0]!r}")


def _close(name: str, owner: Any) -> str:
    import difflib

    near = difflib.get_close_matches(name, dir(owner), 1)
    return f"; did you mean {near[0]!r}?" if near else ""


def _project_modules() -> list[Any]:
    """The modules of the project and its tests, not those of libraries."""
    found = []
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if isinstance(file, str) and not _is_library(file):
            found.append(module)
    return found


@functools.lru_cache(maxsize=4096)
def _is_library(file: str) -> bool:
    return _installed(file)
