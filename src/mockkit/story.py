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
import itertools
import json
import os
import re
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Generic, ParamSpec, TypeVar, overload

import pytest

from . import Kit
from .events import Message, listens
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


@dataclass(eq=False)
class Step:
    keyword: str
    text: str
    status: str = "passed"  # passed | failed | error
    stubs: list[str] = field(default_factory=list)
    detail: str = ""
    after: str = ""  # a step run by a message: the step that sent it
    late: bool = False  # the problem was found after later steps ran (teardown checks, an unchecked error)
    marks: tuple[int, int] = (0, 0)  # contract violations and unmatched HTTP calls seen when the step started
    ended: tuple[int, int] | None = None  # the same counts when it ended (When steps): steps can run inside others
    entries: list[dict] = field(default_factory=list, repr=False)  # the stub entries this step loaded

    def as_dict(self) -> dict[str, Any]:
        return {
            "keyword": self.keyword,
            "text": self.text,
            "status": self.status,
            "stubs": self.stubs,
            "detail": self.detail,
            "late": self.late,
            "after": self.after,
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


@dataclass
class Consumer:
    source: str
    text: str
    handler: Callable[..., Any]
    delivered: int = 0
    poller: bool = False  # an SQS event source mapping: batches, retries, dead-letter queue (see Story.on)
    batch_size: int = 10
    report_batch_item_failures: bool = False
    max_receive_count: int | None = None
    dead_letter: str | None = None
    timeout: float = 3.0  # Lambda's default; only a poller enforces it
    function_name: str = ""
    retries: int = 0  # asynchronous sources: extra tries for a failing function (AWS makes up to 2)


DEFAULT_MAX_RECEIVES = 10  # a poller with no dead-letter queue gives a failing message this many receives


@contextmanager
def _lambda_env(name: str, region: str) -> Iterator[None]:
    """AWS_LAMBDA_FUNCTION_NAME and AWS_REGION while the handler runs, the old values back after."""
    keys = {"AWS_LAMBDA_FUNCTION_NAME": name, "AWS_REGION": region}
    old = {k: os.environ.get(k) for k in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class LambdaContext:
    """What the Python runtime hands the handler (the fields of AWS's context page)."""

    def __init__(self, c: Consumer, region: str, request_number: int, clock: Any, started: Any) -> None:
        self.function_name = c.function_name
        self.function_version = "$LATEST"
        self.invoked_function_arn = f"arn:aws:lambda:{region}:123456789012:function:{c.function_name}"
        self.memory_limit_in_mb = "128"
        self.aws_request_id = f"00000000-0000-4000-8000-{request_number:012d}"
        self.log_group_name = f"/aws/lambda/{c.function_name}"
        self.log_stream_name = f"2026/01/01/[$LATEST]{request_number:032x}"
        self._timeout, self._clock, self._started = c.timeout, clock, started

    def get_remaining_time_in_millis(self) -> int:
        spent = (self._clock.now() - self._started).total_seconds()
        return max(0, int((self._timeout - spent) * 1000))


DELIVERIES = ("after", "at_once", "twice", "manual")
MAX_DELIVERIES = 50  # a flow that sends itself messages for ever
_STREAMS = ("dynamodb:", "kinesis:")  # delivered by sources.py: in order per shard
_MORE_SOURCES = ("dynamodb", "kinesis", "schedule", "scheduler")


class Story:
    def __init__(self, kit: Kit, base: Path, root: Path, mocks_dir: str = "mocks") -> None:
        self.kit, self.base, self.root, self.mocks_dir = kit, base, root, mocks_dir
        self.steps: list[Step] = []
        self._results: list[Result[Any]] = []
        self._consumers: list[Consumer] = []
        self._pending: list[tuple[Message, Consumer]] = []
        self._stack = threading.local()  # per thread, innermost last: the step a message is sent from
        self._outer: Step | None = None  # the step of the test itself, for messages sent from other threads
        self._groups = itertools.count(1)
        self._in_then = False
        self._broken: BaseException | None = (
            None  # a consumer's error under "at_once": raised after the sender returned
        )
        self._deliveries = 0
        self._delivery = "after"
        self._dead: dict[str, list[Message]] = {}
        self._requests = itertools.count(1)
        self._delayed: list[
            tuple[Message, Consumer]
        ] = []  # sent with DelaySeconds: not visible until the clock gets there
        kit.aws.listeners.append(self._sent)
        kit.clock.listeners.append(self._release)

    # -- given --------------------------------------------------------------------------------------------------
    def given(
        self,
        fact: str | Fact,
        *,
        stub: str | dict | list[str | dict] | None = None,
        run: Callable[[], Any] | None = None,
    ) -> None:
        """A precondition, in business words. `stub` names mock files by business fact: `"stock/kettles_12"` is
        `mocks/stock/kettles_12.json` next to the test; a dict is a mock document built in Python. `run` sets things
        up with code, e.g. `run=lambda: mockkit.table("stock", {"pk": "kettle", "qty": 12})` with moto."""
        __tracebackhide__ = True
        if isinstance(fact, Fact) and stub is not None:
            raise TypeError("given(Fact(...), stub=...): put the stub inside the Fact, not both")
        text, stubs = (fact.text, fact.stub) if isinstance(fact, Fact) else (fact, stub)
        step = self._start("Given", text)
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
        batch_size: int | None = None,
        report_batch_item_failures: bool | None = None,
        max_receive_count: int | None = None,
        dead_letter: str | None = None,
        timeout: float | None = None,
        function_name: str | None = None,
        retries: int | None = None,
        bisect_on_error: bool | None = None,
        on_failure: str | None = None,
    ) -> None:
        """`handler(event, context)` is run for each message from `source`, as its own step: "pack" (an SQS queue),
        "sns:orders", "events:default/OrderPlaced", "s3:bucket/prefix/", "dynamodb:table", "kinesis:stream",
        "schedule:name" (see `tick`). See docs/flows.md; docs/event-sources.md has the stream options.

        `retries=2` (SNS, EventBridge, S3 sources) calls a failing function up to three times in all, as AWS does for
        an asynchronous invocation; the error counts once the retries are used up. The wait between tries is not
        simulated.

        Any of the other keyword arguments makes an SQS consumer a poller, as AWS's event source mapping: up to
        `batch_size`
        (default 10) waiting messages go to the handler in one event; a handler that returns normally deletes them; a
        handler that raises, or runs past `timeout` seconds of the fake clock (default 3), sends the whole batch back
        with a higher receive count; with `report_batch_item_failures` the handler's `batchItemFailures` says which
        messages go back (an invalid answer sends all back); after `max_receive_count` receives a message moves to
        the `dead_letter` queue (`story.dead_letters(name)`), or fails the test if there is none. The handler gets a
        context with `aws_request_id`, `function_name`, `get_remaining_time_in_millis()` and so on, and
        AWS_LAMBDA_FUNCTION_NAME / AWS_REGION are set while it runs."""
        wanted = source if ":" in source else f"sqs:{source}"
        if wanted.partition(":")[0] not in ("sqs", "sns", "events", "s3", *_MORE_SOURCES):
            raise TypeError(
                f"story.on({source!r}): use a queue name, sns:..., events:..., s3:..., dynamodb:..., kinesis:... "
                "or schedule:..."
            )
        if wanted.startswith(_STREAMS):
            if max_receive_count is not None or dead_letter is not None:
                raise TypeError(f"story.on({source!r}): a stream has retries and on_failure, not a dead-letter queue")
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
                    bisect_on_error=bisect_on_error,
                    on_failure=on_failure,
                )
            )
            return
        if bisect_on_error is not None or on_failure is not None:
            raise TypeError(f"story.on({source!r}): bisect_on_error and on_failure are for dynamodb: and kinesis:")
        if wanted.startswith("sqs:") and any(c.source == wanted for c in self._consumers):
            raise TypeError(f"story.on({source!r}): a queue gives each message to one consumer; it already has one")
        if retries is not None:
            if wanted.startswith("sqs:"):
                raise TypeError(
                    f"story.on({source!r}): retries is for SNS, EventBridge and S3; a poller retries by receive count"
                )
            if not 0 <= retries <= 2:
                raise ValueError(
                    f"retries must be 0, 1 or 2 (AWS retries an asynchronous invocation up to twice), not {retries}"
                )
        options = (batch_size, report_batch_item_failures, max_receive_count, dead_letter, timeout)
        if all(o is None for o in options):
            self._consumers.append(Consumer(wanted, text, handler, retries=retries or 0))
            return
        if not wanted.startswith("sqs:"):
            raise TypeError(f"story.on({source!r}): batch_size, max_receive_count and the like are for an SQS queue")
        if batch_size is not None and not 1 <= batch_size <= 10000:
            raise ValueError(f"batch_size must be 1 to 10000, not {batch_size}")
        if max_receive_count is not None and max_receive_count < 1:
            raise ValueError(f"max_receive_count must be at least 1, not {max_receive_count}")
        if timeout is not None and timeout <= 0:
            raise ValueError(f"timeout must be above 0 seconds, not {timeout}")
        name: str = function_name or str(getattr(handler, "__name__", "function"))
        self._consumers.append(
            Consumer(
                wanted,
                text,
                handler,
                poller=True,
                batch_size=batch_size or 10,
                report_batch_item_failures=bool(report_batch_item_failures),
                max_receive_count=max_receive_count,
                dead_letter=dead_letter,
                timeout=timeout or 3.0,
                function_name=name,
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
        """The bodies of the messages a poller moved to the dead-letter queue `queue`, in order."""
        return [m.preview for m in self._dead.get(queue, [])]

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
        Returns the last Result, so a Then can check an expected error."""
        __tracebackhide__ = True
        if times < 1:
            raise ValueError(f"times must be at least 1, not {times}")
        self.check_results()  # an earlier error explains a missing message
        wanted = source if ":" in source else f"sqs:{source}"
        waiting = [(m, c) for m, c in self._pending if c.source == wanted or m.source == wanted]
        count = len({m.group for m, _ in waiting})
        if count != 1:
            raise AssertionError(f"{count} messages from {source!r} are waiting, expected 1{self._waiting()}")
        result: Result[Any] | None = None
        for message, c in waiting:
            self._pending.remove((message, c))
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
        try:
            yield
        finally:
            stack.pop()
            self._outer = outer
            step.ended = len(self.kit.http.contract_violations), len(self.kit.http.unmatched)

    def _waiting(self) -> str:
        return "".join(
            f"\n  waiting: {m.source} (sent in: {m.producer}): {_short(m.preview)}" for m, _ in self._pending
        )

    def _sent(self, message: Message) -> None:
        stack = self._stack.__dict__.get("steps", [])
        sender = stack[-1] if stack else self._outer
        message.producer = sender.text if sender else "the test"
        message.group = next(self._groups)
        for c in self._consumers:
            if not listens(c.source, message.source):
                continue
            one = replace(message)
            if one.visible_at > self.kit.clock.timestamp():
                self._delayed.append((one, c))
            elif self._delivery == "at_once" and sender is not None:
                if self._broken is None:
                    try:
                        self._run_now(one, c)
                    except _PASS_THROUGH:
                        raise
                    except BaseException as e:  # the sender must not see its consumer's error
                        self._broken = e
            else:
                self._pending.append((one, c))

    def _release(self) -> None:
        """The clock moved: messages whose delay has passed become visible and are delivered as the mode says."""
        now = self.kit.clock.timestamp()
        due = [(m, c) for m, c in self._delayed if m.visible_at <= now]
        if not due:
            return
        self._delayed = [x for x in self._delayed if x not in due]
        self._pending.extend(due)
        self._after_when()

    def _run_now(self, message: Message, c: Consumer) -> None:
        result = self._consume(message, c)
        if result._error is not None:
            self._fail(result._step, result._error)
            raise result._error

    def _after_when(self) -> None:
        __tracebackhide__ = True
        if self._broken is not None:
            broken, self._broken = self._broken, None
            raise broken
        while self._pending and self._delivery != "manual":
            message, c = self._pending.pop(0)
            if c.poller:
                self._poll(message, c)
                continue
            for _ in range(2 if self._delivery == "twice" else 1):
                self._run_now(message, c)

    # -- the SQS poller ------------------------------------------------------------------------------------------
    def _poll(self, first: Message, c: Consumer) -> None:
        """One poll: up to batch_size waiting messages for this consumer go to the handler in one event."""
        now = self.kit.clock.timestamp()
        batch = [first]
        for item in list(self._pending):
            if len(batch) >= c.batch_size:
                break
            if item[1] is c and item[0].visible_at <= now:
                batch.append(item[0])
                self._pending.remove(item)
        self._deliveries += 1
        if self._deliveries > MAX_DELIVERIES:
            raise MockError(f"more than {MAX_DELIVERIES} deliveries in one test: does the flow send itself messages?")
        again = " (delivered again)" if first.receives else ""
        step = self._start("When", c.text + again)
        step.after = first.producer
        c.delivered += 1
        clock = self.kit.clock
        started = clock.now()
        event: dict[str, Any] = {"Records": []}
        for m in batch:
            event["Records"] += m.deliver(clock.millis())["Records"]
        region = event["Records"][0].get("awsRegion", "us-east-1")
        context = LambdaContext(c, region, next(self._requests), clock, started)
        failed: list[Message] = []
        problem: str | None = None
        try:
            with self._inside(step), _lambda_env(c.function_name, region):
                value = c.handler(event, context)
            if inspect.iscoroutine(value):
                value.close()
                raise MockError("the handler returned a coroutine: AWS Lambda calls a plain function")
            if (clock.now() - started).total_seconds() > c.timeout:
                problem = f"Task timed out after {c.timeout:.2f} seconds"
                failed = batch
            else:
                failed, problem = self._failed_items(value, batch, c)
        except MockError as e:
            self._fail(step, e)
            raise
        except Exception as e:  # the function failed: the messages go back, as on AWS
            failed, problem = batch, f"{type(e).__name__}: {e}"
        except BaseException as e:
            if not isinstance(e, _PASS_THROUGH):
                self._fail(step, e)
            raise
        for m in failed:
            m.history.append(f"receive {m.receives}: {problem}")
            self._back_or_dead(m, c, step)

    def _failed_items(self, value: Any, batch: list[Message], c: Consumer) -> tuple[list[Message], str | None]:
        """The messages that go back to the queue after a handler that returned `value`."""
        if not c.report_batch_item_failures or value is None:
            return [], None
        bad = "an invalid batchItemFailures response: the whole batch goes back"
        if not isinstance(value, dict):
            return batch, bad
        if "batchItemFailures" not in value or value["batchItemFailures"] is None:
            return [], None
        items = value["batchItemFailures"]
        if not isinstance(items, list):
            return batch, bad
        ids = {r["messageId"]: m for m in batch for r in m.event["Records"]}
        failed = []
        for item in items:
            ident = item.get("itemIdentifier") if isinstance(item, dict) else None
            if not isinstance(ident, str) or ident not in ids:
                return batch, f"{bad} (itemIdentifier {ident!r} is not a message of the batch)"
            failed.append(ids[ident])
        return failed, "reported in batchItemFailures"

    def _back_or_dead(self, m: Message, c: Consumer, step: Step) -> None:
        limit = c.max_receive_count or (None if c.dead_letter else DEFAULT_MAX_RECEIVES)
        if limit is None or m.receives < limit:
            self._pending.append((m, c))  # visible again
            return
        if c.dead_letter is None:
            err = MockError(
                f"a message from {m.source!r} failed {m.receives} times and the poller has no dead-letter queue "
                "(give story.on(..., dead_letter=..., max_receive_count=...)):\n  " + "\n  ".join(m.history)
            )
            self._fail(step, err)
            raise err
        dead = replace(m, source=f"sqs:{c.dead_letter}", receives=0, history=list(m.history))
        dead.event = json.loads(json.dumps(m.event))
        for r in dead.event.get("Records", []):
            r["eventSourceARN"] = r["eventSourceARN"].rsplit(":", 1)[0] + f":{c.dead_letter}"
        self._dead.setdefault(c.dead_letter, []).append(dead)
        self._sent(dead)

    def _consume(self, message: Message, c: Consumer) -> Result[Any]:
        """Run one delivery as its own step."""
        if c.source.startswith(_STREAMS):
            from . import sources

            return sources.consume(self, message, c)  # type: ignore[arg-type]  # `on` made it a StreamConsumer
        self._deliveries += 1
        if self._deliveries > MAX_DELIVERIES:
            raise MockError(f"more than {MAX_DELIVERIES} deliveries in one test: does the flow send itself messages?")
        again = " (delivered again)" if message.receives else ""
        step = self._start("When", c.text + again)
        step.after = message.producer
        result: Result[Any] = Result(step, self)
        c.delivered += 1
        try:
            with self._inside(step):
                for attempt in range(c.retries + 1):
                    try:
                        value = c.handler(message.deliver(self.kit.clock.millis()), None)
                        break
                    except Exception:  # a failed asynchronous invocation is tried again (not a MockError: a test bug)
                        if attempt == c.retries or isinstance(sys.exc_info()[1], MockError):
                            raise
            if inspect.iscoroutine(value):
                value.close()
                raise MockError("the handler returned a coroutine: AWS Lambda calls a plain function")
            result.value = value
        except MockError as e:
            self._fail(step, e)
            raise
        except Exception as e:
            result._error = e
        except BaseException as e:
            if not isinstance(e, _PASS_THROUGH):
                self._fail(step, e)
            raise
        if result._error is not None and hasattr(result._error, "add_note"):
            result._error.add_note(f"[mockkit story] message from {message.producer!r}: {_short(message.preview)}")
        return result

    def check_flow(self) -> None:
        """At the end of the story: a consumer no message reached, or a message nobody was given."""
        problems = [f"no message from {c.source!r} reached: {c.text}" for c in self._consumers if not c.delivered]
        problems += [
            f"a message from {m.source!r} was never delivered (sent in: {m.producer})" for m, _ in self._pending
        ]
        if problems:
            raise MockError("\n".join(problems))

    # -- then ---------------------------------------------------------------------------------------------------
    @contextmanager
    def then(self, text: str) -> Iterator[None]:
        """An expected outcome, in business words; put plain `assert`s inside the block."""
        __tracebackhide__ = True
        step = self._start("Then", text)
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
            unchecked = next((r for r in self._results if r._error is not None and not r._checked), None)
            if unchecked is not None and isinstance(e, Exception) and e.__cause__ is None:
                unchecked._checked = True  # shown here as the cause; not raised again at the end
                e.__cause__ = unchecked._error
            raise
        finally:
            self._in_then = False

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
            started = [s for s in self.steps if s.marks[which] <= index]
            running = [s for s in started if s.ended is not None and index < s.ended[which]]
            found = running or started
            return found[-1] if found else None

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
            if s.after:
                lines[-1] += f"\n   after: {s.after}"
            if s.status != "passed" and not s.late:
                lines.append("   (the test stopped here)")
                break
        return "\n".join(lines)


def _short(text: str) -> str:
    return text if len(text) <= 200 else text[:200] + "..."


class _WhenBlock:
    """`with story.when("...") as result:` for actions that take several lines; set `result.value` if needed."""

    def __init__(self, story: Story, result: Result[Any]) -> None:
        self.story, self.result = story, result

    def __enter__(self) -> Result[Any]:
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
