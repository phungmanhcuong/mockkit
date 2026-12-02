"""Stories: given / when / then inside normal pytest tests, readable by developers, product and QA.

    @feature("Stock")
    def test_customer_cannot_reserve_more_than_in_stock(story):
        \"\"\"A customer cannot reserve more kettles than are in stock.\"\"\"
        story.given("12 kettles are in stock", stub="stock/kettles_12")
        result = story.when("the customer reserves 50 kettles", inventory.reserve, "kettle", 50)
        with story.then("the reservation is refused as out of stock"):
            assert result.raised(inventory.OutOfStock)

Checks stay plain `assert`s, so pytest's assertion messages work unchanged. `pytest --mockkit-stories=docs/stories.md`
writes the scenarios as a document (see mockkit.stories_doc).
"""

from __future__ import annotations

import inspect
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, ParamSpec, TypeVar, overload

import pytest

from . import Kit
from .spec import MockError

_PASS_THROUGH = (pytest.skip.Exception, pytest.xfail.Exception, KeyboardInterrupt, SystemExit)  # outcomes, not failures

P = ParamSpec("P")
T = TypeVar("T")

feature = pytest.mark.feature
"""`@feature("Stock")`: groups scenarios in the document (a registered pytest marker, so `-m feature` works)."""


@dataclass(frozen=True)
class Fact:
    """A business fact and the stubs that make it true, built in one place so the text cannot drift from the data:

    def in_stock(sku, qty):
        return Fact(f"{qty} {sku}s are in stock", {"aws": [... "qty": qty ...]})
    """

    text: str
    stub: str | dict | list[str | dict] | None = None


@dataclass
class Step:
    keyword: str
    text: str
    status: str = "passed"  # passed | failed | error
    stubs: list[str] = field(default_factory=list)
    detail: str = ""
    late: bool = False  # the problem was found after later steps ran (teardown checks, an unchecked error)
    marks: tuple[int, int] = (0, 0)  # contract violations and unmatched HTTP calls seen when the step started
    entries: list[dict] = field(default_factory=list, repr=False)  # the stub entries this step loaded

    def as_dict(self) -> dict[str, Any]:
        return {
            "keyword": self.keyword,
            "text": self.text,
            "status": self.status,
            "stubs": self.stubs,
            "detail": self.detail,
            "late": self.late,
        }


class Result(Generic[T]):
    """What `when` produced: a value or an error. An error must be looked at by a `then`, or the test fails with it."""

    def __init__(self, step: Step, story: Story | None = None) -> None:
        self._step, self._story = step, story
        self._value: T | None = None
        self._error: Exception | None = None
        self._checked = False

    @property
    def value(self) -> T:
        """The action's return value; if the action raised, this raises that error (so the failure shows it)."""
        __tracebackhide__ = True
        if self._error is not None:
            self._checked = True
            if self._story is not None:
                self._story._broke(self)  # the failure belongs to the When that raised it
            raise self._error
        return self._value  # type: ignore[return-value]

    @value.setter
    def value(self, v: T) -> None:
        self._value = v

    @property
    def error(self) -> Exception | None:
        self._checked = True
        return self._error

    def raised(
        self, kind: type[BaseException] | tuple[type[BaseException], ...], match: str | re.Pattern[str] | None = None
    ) -> bool:
        """True when the action raised this kind of error (and, with `match`, its message matches, as in
        `pytest.raises(match=...)`: `re.search`)."""
        matched = isinstance(self._error, kind) and (match is None or re.search(match, str(self._error)) is not None)
        if matched:  # `assert not result.raised(KeyError)` must not silence an unexpected error
            self._checked = True
        return matched

    def __repr__(self) -> str:
        return f"Result(error={self._error!r})" if self._error is not None else f"Result(value={self._value!r})"


class Story:
    def __init__(self, kit: Kit, base: Path, root: Path, mocks_dir: str = "mocks") -> None:
        self.kit, self.base, self.root, self.mocks_dir = kit, base, root, mocks_dir
        self.steps: list[Step] = []
        self._results: list[Result[Any]] = []

    # -- given --------------------------------------------------------------------------------------------------
    def given(self, fact: str | Fact, *, stub: str | dict | list[str | dict] | None = None) -> None:
        """A precondition, in business words. `stub` names mock files by business fact: `"stock/kettles_12"` is
        `mocks/stock/kettles_12.json` next to the test; a dict is a mock document built in Python."""
        __tracebackhide__ = True
        if isinstance(fact, Fact) and stub is not None:
            raise TypeError("given(Fact(...), stub=...): put the stub inside the Fact, not both")
        text, stubs = (fact.text, fact.stub) if isinstance(fact, Fact) else (fact, stub)
        step = self._start("Given", text)
        try:
            for i, s in enumerate(stubs if isinstance(stubs, list) else ([] if stubs is None else [stubs])):
                before = len(self.kit.aws.entries), len(self.kit.http.entries)
                step.stubs.append(self._load(s, f"<inline stub {len(self.steps)}.{i + 1}>"))
                step.entries += self.kit.aws.entries[before[0] :] + self.kit.http.entries[before[1] :]
        except Exception as e:
            self._fail(step, e)
            raise

    def _load(self, stub: str | dict, name: str) -> str:
        if isinstance(stub, dict):
            self.kit.load_doc(stub, name=name)
            return name
        path = self.base / stub if stub.endswith(".json") else self.base / Path(self.mocks_dir) / f"{stub}.json"
        if not path.exists():
            raise MockError(f"no stub file for {stub!r}: looked for {os.path.relpath(path, self.base)}")
        self.kit.load(path)
        return Path(os.path.relpath(path, self.root)).as_posix()

    # -- when ---------------------------------------------------------------------------------------------------
    @overload
    def when(self, text: str, /) -> _WhenBlock: ...

    @overload
    def when(self, text: str, action: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> Result[T]: ...

    def when(self, text: str, action: Callable[..., Any] | None = None, /, *args: Any, **kwargs: Any) -> Any:
        """The action under test. With a callable: runs it now and returns a Result. Without: a `with` block."""
        if action is None and (args or kwargs):
            raise TypeError("story.when(text, action, *args): pass the action as the second positional argument")
        self.check_results()  # an earlier action's error nobody looked at fails here, before a new action
        step = self._start("When", text)
        result: Result[Any] = Result(step, self)
        self._results.append(result)
        if action is None:
            return _WhenBlock(self, result)
        try:
            value = action(*args, **kwargs)
        except MockError as e:  # a request no stub matches is a test problem, never the business outcome
            self._fail(step, e)
            raise
        except Exception as e:  # the outcome to check
            result._error = e
            return result
        except BaseException as e:  # pytest.fail and friends: the step broke
            if not isinstance(e, _PASS_THROUGH):
                self._fail(step, e)
            raise
        if inspect.iscoroutine(value):
            value.close()
            err = TypeError(
                f"{getattr(action, '__name__', action)!s} returned a coroutine: for async code use "
                "`with story.when(...) as result: result.value = await ...`"
            )
            self._fail(step, err)
            raise err
        result.value = value
        return result

    # -- then ---------------------------------------------------------------------------------------------------
    @contextmanager
    def then(self, text: str) -> Iterator[None]:
        """An expected outcome, in business words; put plain `assert`s inside the block."""
        __tracebackhide__ = True
        step = self._start("Then", text)
        try:
            yield
        except BaseException as e:
            if isinstance(e, _PASS_THROUGH):
                raise
            owner = next((r for r in self._results if r._error is e), None)
            if owner is not None:  # `result.value` re-raised the action's error: the When broke, not this Then
                self.steps.remove(step)
                self._broke(owner)
                raise
            self._fail(step, e)
            unchecked = next((r for r in self._results if r._error is not None and not r._checked), None)
            if unchecked is not None and isinstance(e, Exception) and e.__cause__ is None:
                unchecked._checked = True  # shown here as the cause; not raised again at the end
                e.__cause__ = unchecked._error
            raise

    # -- bookkeeping --------------------------------------------------------------------------------------------
    def _start(self, keyword: str, text: str) -> Step:
        step = Step(keyword, text, marks=(len(self.kit.http.contract_violations), len(self.kit.http.unmatched)))
        self.steps.append(step)
        return step

    def _broke(self, r: Result[Any]) -> None:
        """An action's error surfaced through `result.value`: mark its When (once); later steps that ran stay shown."""
        r._checked = True
        if r._step.status == "passed" and r._error is not None:
            self._fail(r._step, r._error)
        r._step.late = r._step is not self.steps[-1]

    def attribute_late_problems(self, unused: bool = True) -> None:
        """Problems the teardown checks will report, tied to the step during which they happened. On a step that
        already failed, they are added to its detail (a 501 from an unmatched HTTP call explains an HTTPError)."""
        http = self.kit.http

        def step_at(index: int, which: int) -> Step | None:
            owner = None
            for s in self.steps:
                if s.marks[which] <= index:
                    owner = s
            return owner

        late = [(step_at(i, 0), f"request {v}") for i, v in enumerate(http.contract_violations)]
        late += [
            (step_at(i, 1), f"no stub matched HTTP {r['method']} {r['path']}") for i, r in enumerate(http.unmatched)
        ]
        for s in self.steps if unused else []:
            late += [(s, f"stub {e['_src']} was never used") for e in s.entries if e["_used"] == 0]
        for step, problem in late:
            if step is None:
                continue
            if step.status == "passed":
                step.status, step.detail, step.late = "failed", problem, True
            elif problem not in step.detail:
                step.detail += f"; {problem}"

    def check_results(self) -> None:
        """An action that raised and was never looked at fails the test with its own error."""
        __tracebackhide__ = True
        for r in self._results:
            if r._error is not None and not r._checked:
                r._checked = True
                self._fail(r._step, r._error, "raised, and no Then checked it")
                r._step.late = r._step is not self.steps[-1]
                raise r._error

    def _fail(self, step: Step, e: BaseException, why: str = "") -> None:
        step.status = "failed" if isinstance(e, AssertionError) and not isinstance(e, MockError) else "error"
        lines = str(e).strip().splitlines() or [""]
        first = lines[0]
        step.detail = f"{type(e).__name__}: {first}" if not isinstance(e, AssertionError) else first
        if isinstance(e, MockError):  # the line that says what differed
            diff = next((ln.strip() for ln in lines if "stub wants" in ln), "")
            step.detail = f"{type(e).__name__}: {first}" + (f"; {diff}" if diff else "")
        if why:
            step.detail = f"{step.detail} ({why})"
        if hasattr(e, "add_note"):  # Python 3.11+: the business step appears in the traceback too
            e.add_note(f"[mockkit story] {step.keyword} failed: {step.text}")

    def transcript(self) -> str:
        icon = {"passed": "✅", "failed": "❌", "error": "💥"}
        lines = []
        for s in self.steps:
            lines.append(f"{icon[s.status]} {s.keyword} {s.text}" + (f"  — {s.detail}" if s.detail else ""))
            if s.status != "passed" and not s.late:
                lines.append("   (the test stopped here)")
                break
        return "\n".join(lines)


class _WhenBlock:
    """`with story.when("...") as result:` for actions that take several lines; set `result.value` if needed."""

    def __init__(self, story: Story, result: Result[Any]) -> None:
        self.story, self.result = story, result

    def __enter__(self) -> Result[Any]:
        return self.result

    def __exit__(self, kind: type[BaseException] | None, e: BaseException | None, tb: Any) -> bool:
        if e is None and inspect.iscoroutine(self.result._value):
            self.result._value.close()
            err = TypeError("result.value is a coroutine: did you forget `await`?")
            self.story._fail(self.result._step, err)
            raise err
        if e is None or isinstance(e, _PASS_THROUGH):
            return False
        if isinstance(e, AssertionError) or not isinstance(e, Exception):
            # a stub mismatch, an `assert` written in the block, pytest.fail: the step broke, not the outcome
            self.story._fail(self.result._step, e)
            return False
        if isinstance(e, Exception):
            self.result._error = e
            return True  # kept for a Then to check
        return False
