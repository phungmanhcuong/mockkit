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

import ast
import functools
import inspect
import itertools
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, ParamSpec, TypeVar, overload

import pytest

from . import Kit
from .clock import Clock
from .events import Message, listens, queue_source, to_queue
from .flow import (
    ASYNC_WAITS,
    DEDUPLICATION_SECONDS,
    DEFAULT_MAX_RECEIVES,
    DEFAULT_TIMEOUT,
    MAX_DELAY,
    MAX_TIMEOUT,
    MAX_VISIBILITY,
    StreamConsumer,
    Waiting,
    check_seconds,
    event_region,
    failed_invocation,
    lambda_env,
)
from .flow import Consumer as Consumer  # also imported from here (cases.py)
from .flow import LambdaContext as LambdaContext
from .spec import MockError, either
from .weak import _tree as source_tree

if TYPE_CHECKING:
    from .router import Refusal, Router

_PASS_THROUGH = (pytest.skip.Exception, pytest.xfail.Exception, KeyboardInterrupt, SystemExit)  # outcomes, not failures

P = ParamSpec("P")
T = TypeVar("T")

feature = pytest.mark.feature
"""`@feature("Stock")`: groups scenarios in the document (a registered pytest marker, so `-m feature` works).
`@feature(rule="Never sell what is not there")`: the business rule that a scenario is an example of."""


@dataclass(frozen=True)
class Fact:
    """A business fact and the stubs that make it true, built in one place so the text cannot drift from the data:

    def in_stock(sku, qty):
        return Fact(f"{qty} {sku}s are in stock", {"aws": [... "qty": qty ...]})
    """

    text: str
    stub: str | dict | list[str | dict] | None = None
    table: list[dict[str, Any]] | None = None  # shown under the text


@dataclass(eq=False)
class Step:
    keyword: str
    text: str
    status: str = "passed"  # passed | failed | error
    stubs: list[str] = field(default_factory=list)
    detail: str = ""
    after: str = ""  # a step run by a message: the step that sent it
    table: list[list[str]] = field(default_factory=list)  # the names of the columns, then the rows
    setup: bool = False  # told by a fixture, before the test itself
    late: bool = False  # the problem was found after later steps ran (teardown checks, an unchecked error)
    marks: tuple[int, int] = (0, 0)  # contract violations and unmatched HTTP calls seen when the step started
    ended: tuple[int, int] | None = None  # the same counts when it ended (When steps): steps can run inside others
    entries: list[dict] = field(default_factory=list, repr=False)  # the stub entries this step loaded
    trail: tuple[Consumer, ...] = field(default=(), repr=False)  # a step run by a message: the consumers up to this one

    def as_dict(self) -> dict[str, Any]:
        return {
            "keyword": self.keyword,
            "text": self.text,
            "status": self.status,
            "stubs": self.stubs,
            "detail": self.detail,
            "late": self.late,
            "after": self.after,
            "table": self.table,
            "setup": self.setup,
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
            if self._story is not None and not self._story._in_then:  # a Then blames the When if it lets this out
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


DELIVERIES = ("after", "at_once", "twice", "manual")
MODES = ("direct", "poller")
KINDS = ("sqs", "sns", "events", "s3", "lambda", "dynamodb", "kinesis", "schedule", "scheduler")  # of a source
NOBODY = {  # a message nobody accepted, by the kind of its source
    "sns": "no subscription accepted this message",
    "events": "no rule matched this event",
    "s3": "no notification of the bucket matched this event",
}
MAX_DELIVERIES = 50  # to one consumer, of one message or in one chain of messages: a flow that never ends


class Story:
    def __init__(self, kit: Kit, base: Path, root: Path, mocks_dir: str = "mocks") -> None:
        self.kit, self.base, self.root, self.mocks_dir = kit, base, root, mocks_dir
        self.steps: list[Step] = []
        self._results: list[Result[Any]] = []
        self._consumers: list[Consumer] = []
        self._waiting = Waiting()
        self._stack = threading.local()  # per thread, innermost last: the step a message is sent from
        self._outer: Step | None = None  # the step of the test itself, for messages sent from other threads
        self._groups = itertools.count(1)
        self._in_then = False
        self._idle: list[Step] = []  # a Then or a When with no `with` and no action: only words
        self._empty: list[Step] = []  # a Then whose block holds only `pass`
        self.in_test = False  # the test itself runs: what was told before came from fixtures
        self.planned = False  # nothing but words so far
        self._broken: BaseException | None = (
            None  # a consumer's error under "at_once": raised after the sender returned
        )
        self._running = 0  # handlers running now
        self._delivery = "after"
        self._dead: dict[str, list[Message]] = {}
        self._requests = itertools.count(1)
        self._deduplicated: dict[tuple[str, str], float] = {}  # FIFO queue and id: when it was first sent
        self._router: Router | None = None  # what moto delivers; from the first consumer on
        self._refusals: list[Refusal] = []
        self._unheard: list[str] = []  # topics, buses and buckets a message went to, and no consumer is there
        kit.aws.listeners.append(self._requested)
        kit.aws.watchers.append(self._called)
        kit.clock.listeners.append(self._release)

    # -- given --------------------------------------------------------------------------------------------------
    def given(
        self,
        fact: str | Fact,
        *,
        stub: str | dict | list[str | dict] | None = None,
        run: Callable[[], Any] | None = None,
        table: list[dict[str, Any]] | None = None,
    ) -> None:
        """A precondition, in business words. `stub` names mock files by business fact: `"stock/kettles_12"` is
        `mocks/stock/kettles_12.json` next to the test; a dict is a mock document built in Python. `run` sets things
        up with code, e.g. `run=lambda: mockkit.table("stock", {"pk": "kettle", "qty": 12})` with moto. `table`, a list
        of dicts, is shown under the text; use the same list in `run` or `stub`, so that both say the same."""
        __tracebackhide__ = True
        if isinstance(fact, Fact) and (stub is not None or table is not None):
            raise TypeError("given(Fact(...), stub=... or table=...): put it inside the Fact, not both")
        text, stubs = (fact.text, fact.stub) if isinstance(fact, Fact) else (fact, stub)
        step = self._start("Given", text, fact.table if isinstance(fact, Fact) else table)
        try:
            for i, s in enumerate(stubs if isinstance(stubs, list) else ([] if stubs is None else [stubs])):
                before = len(self.kit.aws.entries), len(self.kit.http.entries), len(self.kit.mysql.entries)
                step.stubs.append(self._load(s, f"<inline stub {len(self.steps)}.{i + 1}>"))
                step.entries += (
                    self.kit.aws.entries[before[0] :]
                    + self.kit.http.entries[before[1] :]
                    + self.kit.mysql.entries[before[2] :]
                )
            if run is not None:
                with self._inside(step):
                    made = run()
                if inspect.iscoroutine(made):
                    made.close()
                    raise TypeError("run= returned a coroutine: pass a plain function")
        except BaseException as e:
            if not isinstance(e, _PASS_THROUGH):
                self._fail(step, e)
            raise
        if run is not None:
            self._after_when()

    def _load(self, stub: str | dict, name: str) -> str:
        if isinstance(stub, dict):
            self.kit.load_doc(stub, name=name)
            return name
        if stub.endswith((".json", ".jsonnet")):
            path = self.base / stub
        else:
            path = either(self.base / Path(self.mocks_dir) / f"{stub}.json")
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
            self._idle.append(step)  # until its block starts
            return _WhenBlock(self, result)
        try:
            with self._inside(step):
                value = action(*args, **kwargs)
        except MockError as e:  # a request no stub matches is a test problem, never the business outcome
            self._fail(step, e)
            raise
        except Exception as e:  # the outcome to check
            result._error = e
        except BaseException as e:  # pytest.fail and friends: the step broke
            if not isinstance(e, _PASS_THROUGH):
                self._fail(step, e)
            raise
        if result._error is not None:
            self._after_when()  # messages sent before the error are on their way all the same
            return result
        if inspect.iscoroutine(value):
            value.close()
            err = TypeError(
                f"{getattr(action, '__name__', action)!s} returned a coroutine: for async code use "
                "`with story.when(...) as result: result.value = await ...`"
            )
            self._fail(step, err)
            raise err
        result.value = value
        self._after_when()
        return result

    # -- flow: A -> B -> C ---------------------------------------------------------------------------------------
    def on(
        self,
        source: str,
        text: str,
        handler: Callable[..., Any],
        *,
        mode: str | None = None,
        batch_size: int | None = None,
        report_batch_item_failures: bool | None = None,
        max_receive_count: int | None = None,
        dead_letter: str | None = None,
        visibility_timeout: int | None = None,
        timeout: float | None = None,
        function_name: str | None = None,
        delay_seconds: int | None = None,
        retries: int | None = None,
        retry_waits: bool = False,
        on_failure: str | None = None,
        bisect_on_error: bool | None = None,
        events: list[str] | None = None,
        policy: Any = None,
    ) -> None:
        """`handler(event, context)` is run for each message from `source`, as its own step: "pack" (an SQS queue,
        or its ARN), "sns:orders", "events:default/OrderPlaced", "s3:bucket/prefix/", "lambda:tax" (`Invoke` with
        InvocationType "Event"), "schedule:nightly" (see `tick`), "dynamodb:table" or "kinesis:stream". See
        docs/flows.md.

        A stream has the options `batch_size` (default 100), `retries` (default: no limit), `on_failure`,
        `bisect_on_error`, `report_batch_item_failures`, `timeout` and `function_name`; see docs/event-sources.md.

        The others, but for the queue, are asynchronous invocations. `retries=2` calls a failing function up to three
        times in all, as AWS does by default (here the default is no retry); with `retry_waits=True` the tries are one
        and two minutes of `kit.clock` apart, else they follow at once. When the last try failed, the event goes to the
        `dead_letter` queue and the invocation record to the `on_failure` queue; with neither, the error fails the test.
        `timeout` or `function_name` give such a handler a context and Lambda's environment too.

        `mode="poller"`, or any of the options from `batch_size` to `function_name`, makes an SQS consumer a poller, as
        AWS's event source mapping: up to `batch_size` (default 10) waiting messages go to the handler in one event; a
        handler that returns normally deletes them; a handler that raises, or runs past `timeout` seconds (default 3),
        sends the whole batch back with a higher receive count; with `report_batch_item_failures` the handler's
        `batchItemFailures` says which messages go back (an invalid answer sends all back); after `max_receive_count`
        receives a message moves to the `dead_letter` queue (`story.dead_letters(name)`), or fails the test if there
        is none. A message that goes back is visible again at once, or `visibility_timeout` seconds of `kit.clock`
        after it was received. The handler gets a context with `aws_request_id`, `function_name`,
        `get_remaining_time_in_millis()` and so on, and Lambda's environment variables are set while it runs.
        `mode="direct"` is the default without these options: one record per call, no context, an error is an error.

        `delay_seconds` is the DelaySeconds attribute of the queue; a queue in moto brings its own.

        When moto holds the topic, bus or bucket and it calls functions, `function_name` (a name or ARN) says which of
        them the handler is; its subscription, rule or notification then decides what it gets (see docs/flows.md).
        `events=["ObjectCreated:*"]` names the S3 event types the handler is for; the default is all.

        `policy` is the IAM policy of this function's role (a document, a path, or `{"file": ..., "values": ...}`). It
        holds while the handler runs, instead of the `policy` of the test (see docs/permissions.md)."""
        wanted, queue_arn = queue_source(source)
        service = wanted.partition(":")[0]
        if service in self.kit.simulators and service in ("sqs", "sns", "dynamodb"):
            raise MockError(
                f"story.on({source!r}): a flow takes its messages from moto, and simulators=[{service!r}] answers "
                f"here; use moto=[{service!r}] for this test (docs/simulators.md)"
            )
        self._follow_moto()
        if function_name is not None and ":function:" in function_name:
            function_name = function_name.rpartition(":function:")[2].partition(":")[0]
        if wanted.partition(":")[0] not in KINDS:
            others = ", ".join(f"{k}:..." for k in KINDS[1:-1])
            raise TypeError(f"story.on({source!r}): use a queue name, {others} or {KINDS[-1]}:...")
        role = None
        if policy is not None:
            who = function_name or str(getattr(handler, "__name__", "function"))
            role = self.kit.aws.access.role(who, policy, self.kit.base)
        types = tuple(e.removeprefix("s3:") for e in events or ())
        if events is not None and not wanted.startswith("s3:"):
            raise TypeError(f"story.on({source!r}): events is for an s3: source")
        for e in types:
            from .sources import S3_EVENTS

            if not any(fnmatchcase(name, e) for name in S3_EVENTS):
                raise ValueError(f"story.on({source!r}): events: {e!r} is none of {', '.join(S3_EVENTS)}")
        self.kit.looked_at_all = True  # the message goes on to this function: it sees what was sent (weak.py)
        if wanted.startswith(("dynamodb:", "kinesis:")):
            queue_only = (mode, max_receive_count, dead_letter, visibility_timeout, delay_seconds)
            if retry_waits or any(o is not None for o in queue_only):
                raise TypeError(
                    f"story.on({source!r}): a stream has batch_size, retries, on_failure, bisect_on_error, "
                    "report_batch_item_failures, timeout and function_name; the other options are not for it"
                )
            from . import sources

            self._consumers.append(
                sources.stream_consumer(
                    self,
                    wanted,
                    text,
                    handler,
                    batch_size=batch_size,
                    report_batch_item_failures=report_batch_item_failures,
                    timeout=timeout,
                    function_name=function_name,
                    retries=retries,
                    on_failure=on_failure,
                    bisect_on_error=bisect_on_error,
                )
            )
            self._consumers[-1].role = role
            return
        if bisect_on_error is not None:
            raise TypeError(f"story.on({source!r}): bisect_on_error is for dynamodb: and kinesis: streams")
        sqs = wanted.startswith("sqs:")
        same = [c.queue_arn for c in self._consumers if c.source == wanted]
        if sqs and same and (queue_arn is None or None in same or queue_arn in same):
            raise TypeError(f"story.on({source!r}): a queue gives each message to one consumer; it already has one")
        if mode is not None and mode not in MODES:
            raise ValueError(f"story.on({source!r}): mode is one of {', '.join(MODES)}, not {mode!r}")
        if sqs and (retries is not None or retry_waits or on_failure is not None):
            raise TypeError(
                f"story.on({source!r}): retries, retry_waits and on_failure are for SNS, EventBridge, S3, lambda:, "
                "schedule: and stream sources; a poller retries by receive count"
            )
        if retries is not None and not 0 <= retries <= 2:
            raise ValueError(
                f"retries must be 0, 1 or 2 (AWS retries an asynchronous invocation up to twice), not {retries}"
            )
        if retry_waits and not retries:
            raise ValueError("retry_waits=True needs retries=1 or retries=2: there is no second try to wait for")
        runtime = timeout is not None or function_name is not None
        queue_options = (batch_size, report_batch_item_failures, max_receive_count, visibility_timeout)
        asks = mode == "poller" or any(o is not None for o in queue_options)
        if not sqs and (asks or delay_seconds is not None):
            raise TypeError(f"story.on({source!r}): batch_size, max_receive_count and the like are for an SQS queue")
        if not sqs and any((q or "").endswith(".fifo") for q in (dead_letter, on_failure)):
            raise ValueError(  # https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-retain-records.html
                f"story.on({source!r}): dead_letter and on_failure of an asynchronous function take a standard queue"
            )
        poller = sqs and (asks or runtime or dead_letter is not None)
        if mode == "direct" and poller:
            raise TypeError(f"story.on({source!r}): the options of a poller do not go with mode='direct'")
        if batch_size is not None and not 1 <= batch_size <= 10000:
            raise ValueError(f"batch_size must be 1 to 10000, not {batch_size}")
        if max_receive_count is not None and max_receive_count < 1:
            raise ValueError(f"max_receive_count must be at least 1, not {max_receive_count}")
        if timeout is not None and timeout <= 0:
            raise ValueError(f"timeout must be above 0 seconds, not {timeout}")
        if timeout is not None and timeout > MAX_TIMEOUT:
            raise ValueError(f"timeout must be at most {MAX_TIMEOUT} seconds, Lambda's maximum, not {timeout}")
        check_seconds("delay_seconds", delay_seconds, MAX_DELAY)
        check_seconds("visibility_timeout", visibility_timeout, MAX_VISIBILITY)
        if visibility_timeout is not None and (timeout or DEFAULT_TIMEOUT) > visibility_timeout:
            raise ValueError(  # https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html
                f"the function timeout of {timeout or DEFAULT_TIMEOUT:g} seconds is over the queue's visibility "
                f"timeout of {visibility_timeout} seconds: Lambda refuses to connect them"
            )
        if poller and dead_letter is not None:
            if max_receive_count is None:
                raise ValueError(
                    f"dead_letter={dead_letter!r} needs max_receive_count=: after how many receives a message moves "
                    "there (a queue's redrive policy has both, deadLetterTargetArn and maxReceiveCount)"
                )
            if dead_letter.endswith(".fifo") != wanted.endswith(".fifo"):  # API_CreateQueue, the note on RedrivePolicy
                raise ValueError(
                    f"dead_letter={dead_letter!r}: a FIFO queue has a FIFO dead-letter queue, and a standard queue a "
                    "standard one"
                )
        self._consumers.append(
            Consumer(
                wanted,
                text,
                handler,
                poller=poller,
                batch_size=batch_size or 10,
                report_batch_item_failures=bool(report_batch_item_failures),
                max_receive_count=max_receive_count,
                dead_letter=dead_letter,
                timeout=timeout or DEFAULT_TIMEOUT,
                wall_timeout=timeout is not None,
                function_name=function_name or str(getattr(handler, "__name__", "function")),
                named=function_name is not None,
                queue_arn=queue_arn,
                events=types,
                runtime=poller or runtime,
                retries=retries or 0,
                retry_waits=retry_waits,
                on_failure=on_failure,
                delay_seconds=delay_seconds,
                visibility_timeout=visibility_timeout,
                role=role,
            )
        )

    def tick(self, name: str, *, at: datetime | None = None, input: Any = None) -> None:
        """The schedule `name` fires once, now by `kit.clock` or at the time `at` (the clock is set to it), and runs
        the consumers registered with `story.on("schedule:name", ...)` (an EventBridge rule) or `"scheduler:name"`
        (EventBridge Scheduler). `input` is the constant input of the target."""
        __tracebackhide__ = True
        from . import sources

        self.check_results()
        sources.tick(self, name, at, input)

    def dead_letters(self, queue: str) -> list[str]:
        """The bodies of the messages that reached the dead-letter queue or on-failure queue `queue`, in order."""
        return [m.preview for m in self._dead.get(queue, [])]

    def dropped(self, source: str) -> list[str]:
        """The bodies of the messages that a filter policy, a rule's pattern or a notification's filter kept from a
        consumer, in order. `source` is where they were sent ("sns:orders": no subscription accepted them) or the
        consumer's own ("pack"). A message you asked for this way is meant to be dropped and does not fail the test."""
        wanted, arn = queue_source(source)
        found = [
            r
            for r in self._refusals
            if (not r.accepted and listens(wanted, r.message.source))
            or any(c.source == wanted and arn in (None, c.queue_arn) for c in r.consumers)
        ]
        for r in found:
            r.looked = True
        return [r.message.preview for r in found]

    @property
    def delivery(self) -> str:
        """When messages reach their consumer: "after" the step that sent them (default), "at_once" (before the sending
        code goes on, as a very fast queue would), "twice" (each one delivered two times), or "manual" (`deliver`)."""
        return self._delivery

    @delivery.setter
    def delivery(self, how: str) -> None:
        if how not in DELIVERIES:
            raise ValueError(f"story.delivery is one of {', '.join(DELIVERIES)}, not {how!r}")
        self._delivery = how

    def deliver(self, source: str, *, times: int = 1) -> Result[Any]:
        """With `delivery = "manual"`: hand the one waiting message from `source` to its consumers, `times` times.
        For a poller: one batch of the waiting messages (up to `batch_size`), `times` times; what fails waits again.
        Returns the last Result, so a Then can check an expected error."""
        __tracebackhide__ = True
        if times < 1:
            raise ValueError(f"times must be at least 1, not {times}")
        self.check_results()  # an earlier error explains a missing message
        wanted, arn = queue_source(source)
        waiting = [(m, c) for m, c in self._waiting.visible if c.source == wanted or m.source == wanted]
        waiting = [(m, c) for m, c in waiting if arn in (None, m.record.get("eventSourceARN"))]
        poller = next((c for _, c in waiting if c.poller), None)
        if poller is not None:
            batch = self._waiting.take(poller, poller.batch_size)
            if not batch:
                raise AssertionError(
                    f"the messages from {source!r} wait for an earlier message of its MessageGroupId{self._left()}"
                )
            return self._poll(poller, batch, times)
        count = len({m.group for m, _ in waiting})
        if count != 1:
            raise AssertionError(f"{count} messages from {source!r} are waiting, expected 1{self._left()}")
        result: Result[Any] | None = None
        for message, c in waiting:
            self._waiting.remove(message, c)
            for n in range(times):
                result = self._consume(message, c)
                if n + 1 == times:  # an earlier failed delivery is followed by another one, as with a real queue
                    self._results.append(result)
        assert result is not None
        return result

    @contextmanager
    def _inside(self, step: Step) -> Iterator[None]:
        """Messages sent by this thread now come from `step`."""
        stack = self._stack.__dict__.setdefault("steps", [])
        outer, self._outer = self._outer, self._outer or step
        stack.append(step)
        try:  # a When is the code under test, also a handler written in the test file
            with self.kit.aws.access.as_role() if step.keyword == "When" else nullcontext():
                yield
        finally:
            stack.pop()
            self._outer = outer
            step.ended = len(self.kit.http.contract_violations), len(self.kit.http.unmatched)

    def _left(self) -> str:
        lines = [
            f"\n  waiting: {m.source} (sent in: {m.producer}): {_short(m.preview)}" for m, _ in self._waiting.visible
        ]
        lines += [f"\n  {self._hidden(m)}" for m, _ in self._waiting.hidden]
        return "".join(lines + [f"\n  {self._refusal(r)}" for r in self._refusals if not r.looked])

    def _hidden(self, m: Message) -> str:
        """Which message the clock has not reached, and how far it is."""
        until = datetime.fromtimestamp(m.visible_at, timezone.utc)
        wait = m.visible_at - self.kit.clock.timestamp()
        return (
            f"a message from {m.source!r} was never delivered (sent in: {m.producer}): {_short(m.preview)}\n    it is "
            f"hidden until {Clock(until).iso()} and the clock is at {self.kit.clock.iso()}: "
            f"clock.advance(seconds={wait:g}) delivers it"
        )

    def _follow_moto(self) -> None:
        """From the first consumer on, moto's deliveries are followed until the kit ends."""
        if self._router is None and self.kit.moto_runs:
            from .router import Router

            self._router = Router(self)
            self._router.start()
            self.kit.on_stop(self._router.stop)

    def _refused(self, refusal: Refusal) -> None:
        refusal.message.producer = self._sender()[0]
        self._refusals.append(refusal)

    def _refusal(self, r: Refusal) -> str:
        kind = r.message.source.partition(":")[0]
        what = NOBODY[kind] if not r.accepted else f"{r.consumers[0].source!r} did not get this message"
        ask = r.message.source if not r.accepted else r.consumers[0].source
        ask = ask if kind != "s3" or r.accepted else ask.partition("/")[0]
        return (
            f"{what}: {r.message.source!r} (sent in: {r.message.producer}): {_short(r.message.preview)}\n{r.text}\n"
            f"    if it is meant to be dropped, say so after the step: assert story.dropped({ask!r}) == [...]"
        )

    def _requested(self, message: Message) -> None:
        """A message as the request says it. When moto took the request, what moto delivered counts instead."""
        followed = message.source.partition(":")[0] in {"sqs", "sns", "events", "s3"} & set(self.kit.moto)
        if self._router is None or not (message.moto and followed):
            self._sent(message)

    def _sent(self, message: Message) -> None:
        """A successful call put a message on its way."""
        if message.fifo_group is not None:
            if message.delay:  # API_SendMessage: "When you set FifoQueue, you can't set DelaySeconds per message"
                self._broken = self._broken or MockError(
                    f"DelaySeconds={message.delay} on a message to {message.source!r}: AWS refuses it, a FIFO queue "
                    "has a delay only as a queue attribute (story.on(..., delay_seconds=...))"
                )
                return
            now, key = (
                self.kit.clock.timestamp(),
                (message.record["eventSourceARN"], message.record["attributes"]["MessageDeduplicationId"]),
            )
            with self._waiting.lock:  # two threads may send the same id
                duplicate = now - self._deduplicated.get(key, -DEDUPLICATION_SECONDS) < DEDUPLICATION_SECONDS
                if not duplicate:
                    self._deduplicated[key] = now
            if duplicate:
                self._moto(message, "delete")  # accepted, and not delivered
                return
        self._send(message)

    def _sender(self) -> tuple[str, tuple[Consumer, ...], Step | None]:
        """The step this thread is in: its text, the consumers up to it, the step."""
        stack = self._stack.__dict__.get("steps", [])
        sender = stack[-1] if stack else self._outer
        return (sender.text, sender.trail, sender) if sender else ("the test", (), None)

    def _send(self, message: Message, to: list[Consumer] | None = None) -> None:
        """The one place where a message enters the flow, whoever sent it. It goes to the consumers `to` (the router
        knows them), or to every consumer of its source: now, after this step, or when the clock gets there."""
        message.producer, message.trail, sender = self._sender()
        message.group = message.group or next(self._groups)
        now = self.kit.clock.timestamp()
        takers = [c for c in self._consumers if c.wants(message)] if to is None else to
        if not takers and to is None and message.source.startswith(("sns:", "events:", "s3:")):
            self._unheard.append(message.source)
        for c in takers:
            one = replace(message)
            if one.delay is None and one.record:
                one.visible_at = now + (
                    self._moto(one, "delay_seconds") or 0 if c.delay_seconds is None else c.delay_seconds
                )
            if one.visible_at > now or self._delivery != "at_once" or sender is None:
                self._waiting.add(one, c, now)
            elif self._broken is None:
                try:
                    if c.poller:
                        self._waiting.add(one, c, now)
                        self._drain(c)
                    else:
                        self._run_now(one, c)
                except _PASS_THROUGH:
                    raise
                except BaseException as e:  # the sender must not see its consumer's error
                    self._broken = e

    def _called(self, service: str, operation: str, p: dict, answer: dict) -> None:
        """After every successful call: what moto delivered because of it, and what a handler did to its message."""
        self._own_backoff(service, operation, p, answer)
        if self._router is not None:
            try:
                self._router.collect()
            except MockError as e:  # the sender must not see it
                self._broken = self._broken or e

    def _own_backoff(self, service: str, operation: str, p: dict, answer: dict) -> None:
        """A handler that deletes a message itself, or changes its visibility (its own backoff), as many workers do."""
        if service != "sqs" or not operation.startswith(("DeleteMessage", "ChangeMessageVisibility")):
            return
        refused = {f["Id"] for f in answer.get("Failed", [])}
        done = {e["ReceiptHandle"]: e for e in p.get("Entries", [p]) if e.get("Id") not in refused}
        for m in (m for c in self._consumers for m in c.in_flight if m.receipt in done):
            if operation.startswith("Delete"):
                m.deleted = True
            else:
                m.visible_at = self.kit.clock.timestamp() + done[m.receipt]["VisibilityTimeout"]
                m.backoff = True

    def _moto(self, m: Message, what: str, *args: Any) -> Any:
        """Do the same to the message in moto's queue (see moto_queue.py), when moto answers for SQS."""
        if "sqs" not in self.kit.aws.moto or not m.record:
            return None
        from . import moto_queue

        return getattr(moto_queue, what)(m, *args)

    def _release(self) -> None:
        """The clock moved: messages whose time has come become visible and are delivered as the mode says. If a
        handler moved it, they wait until that handler is done."""
        if self._waiting.release(self.kit.clock.timestamp()) and not self._running:
            self._after_when()

    def _run_now(self, message: Message, c: Consumer) -> None:
        result = self._consume(message, c)
        if result._error is not None and not result._checked:
            self._fail(result._step, result._error)
            raise result._error
        clean = [message] if result._error is None and not result._step.detail else []  # not one that is tried again
        for m in self.kit.weather.again(self._delivery, c, clean):
            self._run_now(m, c)

    def _after_when(self) -> None:
        __tracebackhide__ = True
        self._called("", "", {}, {})  # what the queues already held when their consumer was registered
        if self._broken is not None:
            broken, self._broken = self._broken, None
            raise broken
        if self._delivery != "manual":
            self._drain()
        if self._broken is not None:  # a message sent while the others were handled
            self._after_when()

    def _drain(self, only: Consumer | None = None) -> None:
        """Hand over messages until none is left that may go now."""
        __tracebackhide__ = True
        while (item := self._waiting.next(only)) is not None:
            message, c = self.kit.weather.reorder(self._waiting, item)
            if c.poller:
                if batch := self._waiting.take(c, c.batch_size):
                    self._poll(c, batch)
                continue
            if not self._waiting.remove(message, c):  # another thread hands it over
                continue
            for _ in range(2 if self._delivery == "twice" else 1):
                self._run_now(message, c)

    def _count(self, batch: list[Message], c: Consumer) -> None:
        """Stop a flow that sends itself messages, or gets one back, for ever; many messages are no such loop."""
        longest = max(batch, key=lambda m: m.trail.count(c))
        if longest.trail.count(c) >= MAX_DELIVERIES:  # a loop that sends more each round meets AwsMock.max_calls first
            raise MockError(
                f"more than {MAX_DELIVERIES} deliveries to {c.text!r} in one chain of messages: does the flow send "
                f"itself messages?\n  the last one (sent in: {longest.producer}): {_short(longest.preview)}"
            )
        worst = max(batch, key=lambda m: m.receives)
        if worst.receives >= max(MAX_DELIVERIES, c.max_receive_count or 0):
            raise MockError(
                f"more than {worst.receives} receives of one message by {c.text!r}: does it come back for ever?\n"
                f"  the message (sent in: {worst.producer}): {_short(worst.preview)}"
            )

    def _invoke(self, c: Consumer, event: Any, step: Step, region: str, request: int) -> Any:
        """One run of the function. Raises what it raises, or TimeoutError when it ran longer than it may."""
        clock = self.kit.clock
        started, wall = clock.now(), time.monotonic()
        context = LambdaContext(c, region, request, clock, started) if c.runtime else None
        with self._waiting.lock:
            self._running += 1
        try:
            with self._inside(step), self.kit.aws.access.as_role(c.role):
                with lambda_env(context, region) if context else nullcontext():
                    value = c.handler(event, context)
        finally:
            with self._waiting.lock:
                self._running -= 1
        if inspect.iscoroutine(value):
            value.close()
            raise MockError("the handler returned a coroutine: AWS Lambda calls a plain function")
        spent = (clock.now() - started).total_seconds()
        if c.wall_timeout:  # a handler that really sleeps; without `timeout=` a slow test machine must not matter
            spent = max(spent, time.monotonic() - wall)
        if context is not None and spent > c.timeout:
            raise TimeoutError(f"Task timed out after {c.timeout:.2f} seconds")
        return value

    # -- the SQS poller ------------------------------------------------------------------------------------------
    def _poll(self, c: Consumer, batch: list[Message], times: int = 1) -> Result[Any]:
        """A batch goes to the handler in one event. The handler gets what it handled a second time with "twice": the
        copy of a message is not always deleted, and a poller delivers at least once."""
        if isinstance(c, StreamConsumer):
            from . import sources

            return sources.deliver(self, c, batch, times)
        result, handled = self._receive(c, batch)
        again = handled if self._delivery == "twice" else self.kit.weather.again(self._delivery, c, handled)
        for _ in range(times - 1):
            batch = [
                m for m in batch if m in handled or self._waiting.remove(m, c)
            ]  # not one that is a dead letter now
            if batch:
                result, handled = self._receive(c, batch)
        if again:
            self._receive(c, again)
        return result

    def _receive(self, c: Consumer, batch: list[Message]) -> tuple[Result[Any], list[Message]]:
        """One event, one run of the handler; what fails goes back. Returns the result and the messages handled."""
        self._count(batch, c)
        first, clock = batch[0], self.kit.clock
        step = self._start("When", c.text + (" (delivered again)" if first.receives else ""))
        step.after = first.producer
        step.trail = (*max((m.trail for m in batch), key=lambda t: t.count(c)), c)
        c.delivered += 1
        received = clock.timestamp()
        records = []
        for m in batch:
            m.backoff = m.deleted = False
            m.receipt = self._moto(m, "receive") or f"mockkit-receipt-{m.group}-{m.receives + 1}"
            records += m.deliver(clock.millis())["Records"]
        self._waiting.start(batch, c)
        result: Result[Any] = Result(step, self)
        result._checked = True  # a function error is the poller's business, not the test's
        failed: list[Message] = []
        problem: str | None = None
        try:
            region = records[0].get("awsRegion", "us-east-1")
            c.request = next(self._requests)
            result.value = value = self._invoke(c, {"Records": records}, step, region, c.request)
            if isinstance(c, StreamConsumer):
                failed, problem = c.failed_records(value, batch)
            else:
                failed, problem = self._failed_items(value, batch, c)
        except MockError as e:
            self._fail(step, e)
            raise
        except Exception as e:  # the function failed: the messages go back, as on AWS
            result._error = e
            failed, problem = batch, f"{type(e).__name__}: {e}"
        except BaseException as e:
            if not isinstance(e, _PASS_THROUGH):
                self._fail(step, e)
            raise
        finally:
            self._waiting.done(batch, c)
        handled = [m for m in batch if m not in failed]
        for m in handled:
            self._moto(m, "delete")
        failed = [m for m in failed if not m.deleted]
        if failed:
            step.detail = f"{problem}; {len(failed)} of {len(batch)} messages go back"
        for m in failed:
            m.history.append(f"receive {m.receives}: {problem}")
            if isinstance(c, StreamConsumer):  # they stay in their shard (sources.py)
                continue
            if not m.backoff:
                own = self._moto(m, "visibility_timeout") if c.visibility_timeout is None else c.visibility_timeout
                m.visible_at = received + (own or 0)
            self._back_or_dead(m, c, step)
        return result, handled

    def _failed_items(self, value: Any, batch: list[Message], c: Consumer) -> tuple[list[Message], str | None]:
        """The messages that go back to the queue after a handler that returned `value`."""
        if not c.report_batch_item_failures or value is None:
            return [], None
        bad = "an invalid batchItemFailures response: the whole batch goes back"
        try:
            json.dumps(value)
        except (TypeError, ValueError) as e:
            return batch, f"{bad} (it is not JSON: {e})"
        if not isinstance(value, dict):
            return batch, bad
        if "batchItemFailures" not in value or value["batchItemFailures"] is None:
            return [], None
        items = value["batchItemFailures"]
        if not isinstance(items, list):
            return batch, bad
        listed = []
        for item in items:
            ident = item.get("itemIdentifier") if isinstance(item, dict) else None
            found = [m for m in batch if isinstance(ident, str) and m.record["messageId"] == ident]
            if not found:
                return batch, f"{bad} (itemIdentifier {ident!r} is not a message of the batch)"
            if len(found) > 1:
                raise MockError(
                    f"{len(found)} messages of the batch have the MessageId {ident!r}, so batchItemFailures cannot "
                    "name one: let the SendMessage stub answer a new id each time (mockkit.answer, or moto)"
                )
            listed += found
        failed = [m for m in batch if m in listed]  # an id listed twice is one message
        self._check_order(failed, batch)
        return failed, "reported in batchItemFailures"

    @staticmethod
    def _check_order(failed: list[Message], batch: list[Message]) -> None:
        """FIFO: "your function should stop processing messages after the first failure and return all failed and
        unprocessed messages" (https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html)."""
        for m in failed:
            for later in batch[batch.index(m) + 1 :]:
                if m.fifo_group is not None and later.fifo_group == m.fifo_group and later not in failed:
                    raise MockError(
                        f"the handler reported {m.record['messageId']!r} as failed but not "
                        f"{later.record['messageId']!r}, a later message of MessageGroupId {m.fifo_group!r}: the queue "
                        "deletes that one, and the order of the group is lost. With a FIFO queue stop at "
                        "the first failure and return it and all later messages in batchItemFailures"
                    )

    def _back_or_dead(self, m: Message, c: Consumer, step: Step) -> None:
        policy = self._moto(m, "redrive") if c.max_receive_count is None else None  # the queue's own, in moto
        dead_letter, own_limit = policy or (c.dead_letter, c.max_receive_count)
        limit = own_limit or (None if dead_letter else DEFAULT_MAX_RECEIVES)
        if limit is None or m.receives < limit:
            self._waiting.add(m, c, self.kit.clock.timestamp())  # visible again, now or later
            if m.visible_at <= self.kit.clock.timestamp():
                self._moto(m, "give_back")
            return
        if dead_letter is None:
            err = MockError(
                f"a message from {m.source!r} failed {m.receives} times and the poller has no dead-letter queue "
                "(give story.on(..., dead_letter=..., max_receive_count=...)):\n  " + "\n  ".join(m.history)
            )
            self._fail(step, err)
            raise err
        dead = replace(
            m,
            history=list(m.history),
            source=f"sqs:{dead_letter}",
            receives=0,
            first_receive=None,
            receipt="",
            delay=0,
            visible_at=0,
            group=0,
        )
        dead.event = json.loads(json.dumps(m.event))
        dead.record["eventSourceARN"] = dead.record["eventSourceARN"].rsplit(":", 1)[0] + f":{dead_letter}"
        if dead.fifo_group is not None:  # "For FIFO queues, the enqueue timestamp resets" (sqs-dead-letter-queues.html)
            dead.record["attributes"]["SentTimestamp"] = str(self.kit.clock.millis())
        dead.queued = bool(self._moto(m, "move", dead_letter))
        self._dead.setdefault(dead_letter, []).append(dead)
        with self._inside(step):
            self._send(dead)

    # -- one message, one call -----------------------------------------------------------------------------------
    def _consume(self, message: Message, c: Consumer) -> Result[Any]:
        """Run one delivery as its own step."""
        self._count([message], c)
        again = " (delivered again)" if message.receives else ""
        step = self._start("When", c.text + again)
        step.after = message.producer
        step.trail = (*message.trail, c)
        result: Result[Any] = Result(step, self)
        c.delivered += 1
        region = event_region(message.event)
        message.request = message.request or next(self._requests)
        try:
            for attempt in range(message.tries, c.retries + 1):
                message.receipt = self._moto(message, "receive") or ""
                event = message.deliver(self.kit.clock.millis())
                try:
                    result.value = self._invoke(c, event, step, region, message.request)
                    break
                except Exception as e:  # a failed asynchronous invocation is tried again (not a MockError: a test bug)
                    if attempt == c.retries or isinstance(sys.exc_info()[1], MockError):
                        raise
                    if c.retry_waits:
                        wait, now = ASYNC_WAITS[attempt], self.kit.clock.timestamp()
                        self._waiting.add(replace(message, tries=attempt + 1, visible_at=now + wait), c, now)
                        step.detail = f"{type(e).__name__}: {e}; tried again in {wait} seconds"
                        break
            self._moto(message, "delete")
        except MockError as e:
            self._fail(step, e)
            raise
        except Exception as e:
            result._error = e
            self._moto(message, "give_back")
            if self._sent_on(message, c, step, region, e):
                result._checked = True
        except BaseException as e:
            if not isinstance(e, _PASS_THROUGH):
                self._fail(step, e)
            raise
        if not result._checked and result._error is not None and hasattr(result._error, "add_note"):
            result._error.add_note(f"[mockkit story] message from {message.producer!r}: {_short(message.preview)}")
        return result

    def _sent_on(self, message: Message, c: Consumer, step: Step, region: str, error: Exception) -> bool:
        """The event of a function that failed its last try goes to its dead-letter queue and on-failure destination.
        False when it has neither."""
        clock = self.kit.clock
        context = LambdaContext(c, region, message.request, clock, clock.now())
        out = failed_invocation(c, context, message.event, error, c.retries + 1, clock.iso())
        for queue, body, attributes in out:
            record = to_queue(queue, body, attributes, next(self._requests), region, clock)
            self._moto(record, "put")
            self._dead.setdefault(queue, []).append(record)
            with self._inside(step):
                self._send(record)
        if out:
            step.detail = f"{type(error).__name__}: {error}; sent to {' and '.join(queue for queue, _, _ in out)}"
        return bool(out)

    def check_flow(self) -> None:
        """At the end of the story: a consumer no message reached, or a message nobody was given."""
        lost = [r for r in self._refusals if r.lost]
        problems = [self._refusal(r) for r in lost]
        told = [c for r in self._refusals if r.lost or r.looked for c in r.consumers]
        problems += [self._missed(c) for c in self._consumers if not c.delivered and c not in told]
        problems += [
            f"a message from {m.source!r} was never delivered (sent in: {m.producer})" for m, _ in self._waiting.visible
        ]
        problems += [self._hidden(m) for m, _ in self._waiting.hidden]
        if problems:
            raise MockError("\n".join(problems))

    def _missed(self, c: Consumer) -> str:
        """Why no message reached this consumer, as far as mockkit can tell."""
        line = f"no message from {c.source!r} reached: {c.text}"
        line += "".join(f"\n  {self._refusal(r)}" for r in self._refusals if c in r.consumers)
        if c.source.startswith("sqs:") and self._unheard:
            line += (
                f"\n  a message went to {self._unheard[0]!r}, which no story.on takes. Is the queue subscribed to it? "
                "Stubs cannot say so: let moto hold both and connect them (mockkit.subscription, rule, notification)"
            )
        return line

    # -- then ---------------------------------------------------------------------------------------------------
    def then(self, text: str, *, table: list[dict[str, Any]] | None = None) -> AbstractContextManager[None]:
        """An expected outcome, in business words; put plain `assert`s inside the block. `table`, a list of dicts, is
        shown under the text."""
        step = self._start("Then", text, table)
        self._idle.append(step)  # until its block starts
        caller = sys._getframe(1)
        if caller.f_lineno in _empty_blocks(caller.f_code.co_filename):
            self._empty.append(step)
        return _ThenBlock(self, step)

    @contextmanager
    def _checking(self, step: Step) -> Iterator[None]:
        __tracebackhide__ = True
        self._in_then = True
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
            if hasattr(e, "add_note"):  # a message that was filtered away is often why
                for refusal in (r for r in self._refusals if r.lost):
                    e.add_note(f"[mockkit story] {self._refusal(refusal)}")
            unchecked = next((r for r in self._results if r._error is not None and not r._checked), None)
            if unchecked is not None and isinstance(e, Exception) and e.__cause__ is None:
                unchecked._checked = True  # shown here as the cause; not raised again at the end
                e.__cause__ = unchecked._error
            raise
        finally:
            self._in_then = False

    # -- bookkeeping --------------------------------------------------------------------------------------------
    def _start(self, keyword: str, text: str, table: Any = None) -> Step:
        rows = _rows(table, text)
        self.kit.weather.resting = keyword != "When"  # what prepares or checks is not the code under test
        marks = len(self.kit.http.contract_violations), len(self.kit.http.unmatched)
        step = Step(keyword, text, marks=marks, table=rows, setup=not self.in_test)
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
            started = [s for s in self.steps if s.marks[which] <= index]
            running = [s for s in started if s.ended is not None and index < s.ended[which]]
            found = running or started
            return found[-1] if found else None

        late = [(step_at(i, 0), f"request {v}") for i, v in enumerate(http.contract_violations)]
        late += [
            (step_at(i, 1), f"no stub matched HTTP {r['method']} {r['path']}") for i, r in enumerate(http.unmatched)
        ]
        for s in self.steps if unused else []:
            late += [(s, f"stub {e['_src']} was never used") for e in s.entries if self.kit._never_used(e)]
        for step, problem in late:
            if step is None:
                continue
            if step.status == "passed":
                step.status, step.detail, step.late = "failed", problem, True
            elif problem not in step.detail:
                step.detail += f"; {problem}"

    def check_steps(self) -> None:
        """At the end of the test: a step that did nothing must not count as passed (in Cucumber: undefined)."""
        __tracebackhide__ = True
        if any(r._error is not None and not r._checked for r in self._results):
            return  # `check_results` fails with that error, which says more
        why = {
            id(s): f"{s.keyword} {s.text!r} did nothing: "
            + ("write `with story.then(...):` and check the outcome in the block" if s.keyword == "Then" else "")
            + (
                "pass the action, story.when(text, action, ...), or write `with story.when(...):`"
                if s.keyword == "When"
                else ""
            )
            for s in self._idle
        }
        why.update({id(s): f"Then {s.text!r} checks nothing: its block is empty" for s in self._empty})
        found = [s for s in self.steps if id(s) in why]
        if not found:
            return
        error = MockError(
            "\n".join(why[id(s)] for s in found) + "\nA story that is only planned holds nothing but its sentences: no "
            "code, no stubs"
        )
        for s in found:
            s.status, s.detail, s.late = "failed", why[id(s)].split(": ", 1)[1], s is not self.steps[-1]
        raise error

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
            if s.after:
                lines[-1] += f"\n   after: {s.after}"
            lines += [f"     {line}" for line in _aligned(s.table)]
            if s.status != "passed" and not s.late:
                lines.append("   (the test stopped here)")
                break
        return "\n".join(lines)


def _rows(table: Any, text: str) -> list[list[str]]:
    """The table of a step: the names of its columns, then its rows."""
    if table is None:
        return []
    good = isinstance(table, list) and table and all(isinstance(r, dict) and r for r in table)
    if not good:
        raise TypeError(f"{text!r}: table= takes a list of dicts, one for each row; got {table!r}")
    names = list(dict.fromkeys(name for row in table for name in row))
    return [[str(n) for n in names], *([str(row.get(n, "")) for n in names] for row in table)]


def _aligned(table: list[list[str]]) -> list[str]:
    wide = [max(len(row[i]) for row in table) for i in range(len(table[0]))] if table else []
    return ["| " + " | ".join(c.ljust(w) for c, w in zip(row, wide, strict=True)) + " |" for row in table]


@functools.lru_cache(maxsize=512)
def _empty_blocks(file: str) -> frozenset[int]:
    """Lines of a test file with a `.then(...)` whose `with` block holds nothing: `pass`, `...` or a comment as text."""
    try:
        tree = ast.parse(Path(file).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return frozenset()
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)) and all(_nothing(x) for x in node.body):
            for call in (i.context_expr for i in node.items):
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "then":
                    lines.update(range(call.lineno, (call.end_lineno or call.lineno) + 1))
    return frozenset(lines)


def _nothing(node: ast.stmt) -> bool:
    return isinstance(node, ast.Pass) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))


def only_words(function: Any) -> bool:
    """Is the test nothing but sentences: `story.given("...")`, `story.when("...")`, `story.then("...")`? Then somebody
    has planned it, and nobody has built it. False when its source cannot be read."""
    tree = source_tree(getattr(function, "__func__", function))
    body = (
        next((n.body for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), [])
        if tree
        else []
    )
    told = [n for n in body if not _nothing(n)]
    return bool(told) and all(_is_sentence(n) for n in told)


def _is_sentence(node: ast.stmt) -> bool:
    call = node.value if isinstance(node, ast.Expr) else None
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in ("given", "when", "then")
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "story"
        and len(call.args) == 1
        and isinstance(call.args[0], (ast.Constant, ast.JoinedStr))
        and all(k.arg == "table" for k in call.keywords)
    )


class _ThenBlock:
    def __init__(self, story: Story, step: Step) -> None:
        self.story, self.step = story, step
        self._block = story._checking(step)

    def __enter__(self) -> None:
        self.story._idle.remove(self.step)
        self._block.__enter__()

    def __exit__(self, kind: type[BaseException] | None, e: BaseException | None, tb: Any) -> bool | None:
        __tracebackhide__ = True
        return self._block.__exit__(kind, e, tb)


def _short(text: str) -> str:
    return text if len(text) <= 200 else text[:200] + "..."


class _WhenBlock:
    """`with story.when("...") as result:` for actions that take several lines; set `result.value` if needed."""

    def __init__(self, story: Story, result: Result[Any]) -> None:
        self.story, self.result = story, result

    def __enter__(self) -> Result[Any]:
        self.story._idle.remove(self.result._step)
        self._inside = self.story._inside(self.result._step)
        self._inside.__enter__()
        return self.result

    def __exit__(self, kind: type[BaseException] | None, e: BaseException | None, tb: Any) -> bool:
        self._inside.__exit__(None, None, None)
        if e is None and inspect.iscoroutine(self.result._value):
            self.result._value.close()
            err = TypeError("result.value is a coroutine: did you forget `await`?")
            self.story._fail(self.result._step, err)
            raise err
        if e is None:
            self.story._after_when()
            return False
        if isinstance(e, _PASS_THROUGH):
            return False
        if isinstance(e, AssertionError) or not isinstance(e, Exception):
            # a stub mismatch, an `assert` written in the block, pytest.fail: the step broke, not the outcome
            self.story._fail(self.result._step, e)
            return False
        if isinstance(e, Exception):
            self.result._error = e
            self.story._after_when()
            return True  # kept for a Then to check
        return False
