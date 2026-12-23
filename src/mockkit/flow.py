"""The parts of a flow that know nothing of a story: a consumer and its settings, the messages waiting for one, and what
the Lambda runtime gives a function while it runs. story.py delivers the messages.

AWS pages behind the numbers and rules here (read 2026-12-22):
- SQS queue attributes: https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_CreateQueue.html
- FIFO groups and visibility:
  https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html
- deduplication: https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html
- function timeout and memory: https://docs.aws.amazon.com/lambda/latest/api/API_CreateFunction.html
- context: https://docs.aws.amazon.com/lambda/latest/dg/python-context.html
- environment: https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from types import SimpleNamespace
from typing import Any

from .events import Message, listens

DEFAULT_MAX_RECEIVES = 10  # a poller with no dead-letter queue gives a failing message this many receives
DEFAULT_TIMEOUT = 3.0  # API_CreateFunction, Timeout: "The default is 3 seconds, and the maximum allowed value is 1,800"
MAX_TIMEOUT = 1800  # (5,400 only on Lambda Managed Instances, which are not simulated)
MAX_DELAY = 900  # API_CreateQueue, DelaySeconds: "An integer from 0 to 900 seconds"
MAX_VISIBILITY = 43200  # API_CreateQueue, VisibilityTimeout: "An integer from 0 to 43,200 (12 hours)"
ASYNC_WAITS = (60, 120)  # "a one-minute wait between the first two attempts, and two minutes between the second and
# third" (https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html)
DEDUPLICATION_SECONDS = 300  # API_SendMessage: "during the 5-minute deduplication interval"


@dataclass(eq=False)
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
    timeout: float = DEFAULT_TIMEOUT
    wall_timeout: bool = False  # the test gave `timeout`: real seconds count too, not only those of the clock
    function_name: str = ""
    named: bool = False  # the test gave `function_name`; else it is the handler's own name
    queue_arn: str | None = None  # the one queue it is for; None: the only queue of that name
    events: tuple[str, ...] = ()  # S3: the event types it is for, "ObjectCreated:*"; empty: all
    runtime: bool = False  # the handler gets a context object and Lambda's environment
    retries: int = 0  # asynchronous sources: extra tries for a failing function (AWS makes up to 2)
    retry_waits: bool = False  # the tries wait on the clock as long as AWS does (ASYNC_WAITS)
    on_failure: str | None = None  # a queue: the on-failure destination; `dead_letter` is the function's own queue
    delay_seconds: int | None = None  # the queue's DelaySeconds
    visibility_timeout: int | None = None  # None: a returned message is visible again at once
    in_flight: list[Message] = field(default_factory=list)
    request: int = 0  # the number of its last run
    role: Any = None  # access.Role: its own policy; None: the test's

    def wants(self, m: Message) -> bool:
        """By its source, and for S3 by the type of the event."""
        if not listens(self.source, m.source):
            return False
        if self.queue_arn is not None and m.record.get("eventSourceARN") != self.queue_arn:
            return False
        return not self.events or any(fnmatchcase(m.event["Records"][0]["eventName"], e) for e in self.events)


def check_seconds(name: str, value: float | None, most: int) -> None:
    if value is not None and not 0 <= value <= most:
        raise ValueError(f"{name} must be 0 to {most} seconds, not {value}")


class Waiting:
    """Messages on their way to a consumer: the visible ones in the order they are handed over, and the ones hidden
    until a clock time (a delay, a visibility timeout). A message of a FIFO group waits for every earlier one of its
    group: the group's messages stay in the order they were sent.

    A producer may send from several threads, so every change is made under `lock`. Only work on the lists goes there:
    a handler, moto or a listener called under it could wait for a thread that needs it."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.visible: list[tuple[Message, Consumer]] = []
        self.hidden: list[tuple[Message, Consumer]] = []

    def add(self, m: Message, c: Consumer, now: float) -> None:
        with self.lock:
            if m.visible_at > now:
                self.hidden.append((m, c))
                return
            behind = [x for x in self.visible if _same_group(x, (m, c)) and x[0].group > m.group]
            self.visible = [x for x in self.visible if x not in behind] + [(m, c)] + behind

    def put_first(self, messages: list[Message], c: Consumer) -> None:
        """These go before all others."""
        with self.lock:
            self.visible = [(m, c) for m in messages] + list(self.visible)

    def swap(self, a: tuple[Message, Consumer], b: tuple[Message, Consumer]) -> None:
        """Two waiting messages change places (nothing happens when one was taken meanwhile)."""
        with self.lock:
            order = list(self.visible)
            if a in order and b in order:
                i, j = order.index(a), order.index(b)
                order[i], order[j] = b, a
                self.visible = order

    def remove(self, m: Message, c: Consumer) -> bool:
        """The message leaves the queue to be handled; False when it was not there."""
        with self.lock:
            before = len(self.visible) + len(self.hidden)
            self.visible = [x for x in self.visible if x != (m, c)]
            self.hidden = [x for x in self.hidden if x != (m, c)]
            return len(self.visible) + len(self.hidden) < before

    def release(self, now: float) -> bool:
        """The clock moved: messages whose time has come are visible, the earliest first. True when there were any."""
        with self.lock:
            due = sorted((x for x in self.hidden if x[0].visible_at <= now), key=lambda x: x[0].visible_at)
            self.hidden = [x for x in self.hidden if x not in due]
            for m, c in due:
                self.add(m, c, now)
        return bool(due)

    def blocked(self, m: Message, c: Consumer) -> bool:
        """An earlier message of its FIFO group is being handled or is hidden."""
        if m.fifo_group is None:
            return False
        earlier = c.in_flight + [h for h, hc in self.hidden if hc is c and h.group < m.group]
        return any(e.fifo_group == m.fifo_group for e in earlier)

    def next(self, only: Consumer | None = None) -> tuple[Message, Consumer] | None:
        """The first message that can be handed over now (to this consumer)."""
        with self.lock:
            return next((x for x in self.visible if (only is None or x[1] is only) and not self.blocked(*x)), None)

    def take(self, c: Consumer, most: int) -> list[Message]:
        """A batch: up to `most` messages for this consumer leave the queue; a FIFO group is blocked from here on.
        Empty when another thread was first."""
        with self.lock:
            batch = [m for m, mc in self.visible if mc is c and not self.blocked(m, mc)][:most]
            self.visible = [x for x in self.visible if x[0] not in batch]
            self.start([m for m in batch if m.fifo_group is not None], c)
        return batch

    def start(self, batch: list[Message], c: Consumer) -> None:
        """The handler has these messages now."""
        with self.lock:
            c.in_flight = c.in_flight + [m for m in batch if m not in c.in_flight]

    def done(self, batch: list[Message], c: Consumer) -> None:
        with self.lock:
            c.in_flight = [m for m in c.in_flight if m not in batch]


def _same_group(a: tuple[Message, Consumer], b: tuple[Message, Consumer]) -> bool:
    return a[1] is b[1] and a[0].fifo_group is not None and a[0].fifo_group == b[0].fifo_group


@dataclass(frozen=True)
class Dropped:
    """A batch that stream delivery gave up on. `blocked`: only this simulation did; Lambda would go on trying."""

    shard: str
    records: list[Any]
    tries: int
    blocked: bool


@dataclass
class _Batch:
    records: list[Any]
    tries: int = 0  # failed tries that count towards the limit


class Shards:
    """The records of a stream on their way to one function, by Lambda's rules:

    - "Lambda processes records in each shard in order. It stops processing additional records in a shard if your
      function returns an error." (with-kinesis.html) Other shards go on.
    - A failed batch is tried again "until the records expire", or until MaximumRetryAttempts (`limit`) is used up; then
      "Lambda discards the records and continues" (services-dynamodb-errors.html).
    - BisectBatchOnFunctionError (`bisect`) "splits a failed batch into two smaller batches"; "Splitting batches doesn't
      consume the retry quota." (same page)
    - With a partial batch response, "the record with the lowest sequence number" is the checkpoint, and Lambda
      "retries all records starting from that checkpoint"; with bisect "the batch is bisected at the returned
      sequence number" (services-ddb-batchfailurereporting.html).

    All pages are under https://docs.aws.amazon.com/lambda/latest/dg/. `limit=None` is AWS's default; a batch that has
    failed DEFAULT_MAX_RECEIVES times then counts as blocking its shard.

    `invoke(shard, records)` runs the function: how many records, from the first, are done, or None when it failed."""

    def __init__(self, records: dict[str, list[Any]] | None = None) -> None:
        self.records: dict[str, list[Any]] = records or {}
        self.failed: dict[str, list[_Batch]] = {}  # in front of the records of the shard
        self.blocked: set[str] = set()

    def add(self, shard: str, record: Any) -> None:
        self.records.setdefault(shard, []).append(record)

    def first(self, shard: str, records: list[Any]) -> None:
        """These are the next batch of the shard."""
        self.failed.setdefault(shard, []).insert(0, _Batch(records))

    def left(self) -> list[Any]:
        """What the function is not done with, shard by shard."""
        return [r for s in self.records for b in [*self.failed.get(s, []), _Batch(self.records[s])] for r in b.records]

    def run_all(self, invoke: Callable[[str, list[Any]], int | None], c: StreamConsumer) -> Iterator[Dropped]:
        """One batch of every shard in turn, until each shard is empty or blocked."""
        while ready := [s for s in self.records if s not in self.blocked and (self.failed.get(s) or self.records[s])]:
            for shard in ready:
                dropped = self.run(shard, invoke, c)
                if dropped is not None:
                    yield dropped

    def run(self, shard: str, invoke: Callable[[str, list[Any]], int | None], c: StreamConsumer) -> Dropped | None:
        """One batch, once. Returns it when it is given up."""
        waiting = self.failed.setdefault(shard, [])
        if not waiting:
            waiting.append(_Batch(self.records[shard][: c.batch_size]))
            del self.records[shard][: c.batch_size]
        batch = waiting.pop(0)
        done = invoke(shard, batch.records)
        left = batch.records[done or 0 :]
        if not left:
            return None
        if c.bisect and done:
            waiting.insert(0, _Batch(left, batch.tries))
            return None
        if c.bisect and done is None and len(left) > 1:
            middle = (len(left) + 1) // 2
            waiting[:0] = [_Batch(left[:middle], batch.tries), _Batch(left[middle:], batch.tries)]
            return None
        tries = batch.tries + 1
        if tries <= (DEFAULT_MAX_RECEIVES - 1 if c.limit is None else c.limit):
            waiting.insert(0, _Batch(left, tries))
            return None
        if c.limit is None:
            self.blocked.add(shard)
        return Dropped(shard, left, tries, blocked=c.limit is None)


def sequence_number(record: dict) -> str:
    """Of a DynamoDB or Kinesis stream record."""
    return str(record["dynamodb"]["SequenceNumber"] if "dynamodb" in record else record["kinesis"]["sequenceNumber"])


@dataclass(eq=False)
class StreamConsumer(Consumer):
    """An event source mapping on a DynamoDB stream or a Kinesis stream."""

    limit: int | None = None  # MaximumRetryAttempts; None: no limit, as on AWS
    bisect: bool = False
    shards: Shards = field(default_factory=Shards)
    running: bool = False

    def failed_records(self, value: Any, batch: list[Message]) -> tuple[list[Message], str | None]:
        """The records to deliver again after a function that returned `value`, and why. A response AWS cannot read is
        an error of the function: the whole batch failed."""
        if not self.report_batch_item_failures or value is None:
            return [], None
        bad = "an invalid batchItemFailures response: the whole batch failed"
        items = value.get("batchItemFailures") if isinstance(value, dict) else value
        if isinstance(value, dict) and not items:
            return [], None
        if not isinstance(items, list) or not isinstance(value, dict):
            raise ValueError(bad)
        numbers = [sequence_number(m.event["Records"][0]) for m in batch]
        named = [i.get("itemIdentifier") if isinstance(i, dict) else None for i in items]
        for ident in named:
            if ident not in numbers:
                raise ValueError(f"{bad} (itemIdentifier {ident!r} is not a sequence number of the batch)")
        at = min(numbers.index(str(ident)) for ident in named)
        return batch[at:], f"reported in batchItemFailures: {numbers[at]}"


def default_region() -> str:
    return os.environ.get("AWS_DEFAULT_REGION") or os.environ.get("AWS_REGION") or "us-east-1"


def event_region(event: Any) -> str:
    """The Region a function runs in, from its event: the records of a queue, topic, bucket or stream, or an
    EventBridge event. Another event says nothing about it: the Region of the test."""
    records = event.get("Records") if isinstance(event, dict) else None
    first = records[0] if isinstance(records, list) and records else event
    if not isinstance(first, dict):
        return default_region()
    arn = str(first.get("EventSubscriptionArn", "")).split(":")  # SNS has no other field for it
    bus = first.get("region") if "detail-type" in first else None  # in another event `region` is the caller's word
    found = first.get("awsRegion") or bus or (arn[3] if len(arn) > 3 else "")
    return found if found and isinstance(found, str) else default_region()


class LambdaContext:
    """What the Python runtime hands the handler (the fields of AWS's context page). `memory_limit_in_mb` is text, as
    in AWS's runtime client, which reads it from AWS_LAMBDA_FUNCTION_MEMORY_SIZE
    (https://github.com/aws/aws-lambda-python-runtime-interface-client, lambda_context.py); there `client_context` is
    None and the fields of `identity` are None unless a mobile app made the call."""

    def __init__(self, c: Consumer, region: str, request_number: int, clock: Any, started: Any) -> None:
        self.function_name = c.function_name
        self.function_version = "$LATEST"
        self.invoked_function_arn = f"arn:aws:lambda:{region}:123456789012:function:{c.function_name}"
        self.memory_limit_in_mb = "128"  # the default (API_CreateFunction, MemorySize)
        self.aws_request_id = f"00000000-0000-4000-8000-{request_number:012d}"
        self.log_group_name = f"/aws/lambda/{c.function_name}"
        self.log_stream_name = f"2026/01/01/[$LATEST]{request_number:032x}"
        self.client_context = None
        self.identity = SimpleNamespace(cognito_identity_id=None, cognito_identity_pool_id=None)
        self._timeout, self._clock, self._started = c.timeout, clock, started

    def get_remaining_time_in_millis(self) -> int:
        spent = (self._clock.now() - self._started).total_seconds()
        return max(0, int((self._timeout - spent) * 1000))


_ENV_LOCK = threading.Lock()
_RUNNING: list[dict[str, str | None]] = []  # for each function that runs: the environment it found, oldest first


@contextmanager
def lambda_env(context: LambdaContext, region: str) -> Iterator[None]:
    """The variables Lambda defines, while the handler runs; the old values are back when the last one has ended. A
    process has one environment: of functions that run at the same moment, it names the one that started last."""
    values = {
        "AWS_REGION": region,
        "AWS_DEFAULT_REGION": region,
        "AWS_LAMBDA_FUNCTION_NAME": context.function_name,
        "AWS_LAMBDA_FUNCTION_VERSION": context.function_version,
        "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": context.memory_limit_in_mb,
        "AWS_LAMBDA_INITIALIZATION_TYPE": "on-demand",
        "AWS_LAMBDA_LOG_GROUP_NAME": context.log_group_name,
        "AWS_LAMBDA_LOG_STREAM_NAME": context.log_stream_name,
    }
    with _ENV_LOCK:
        run = {k: os.environ.get(k) for k in values}  # as it was before this function
        _RUNNING.append(run)
        os.environ.update(values)
    try:
        yield
    finally:
        with _ENV_LOCK:
            at = next(i for i, r in enumerate(_RUNNING) if r is run)
            del _RUNNING[at]
            if at < len(_RUNNING):  # one that started later still runs, with its own values: what was before is
                _RUNNING[at].update(run)  # now for that one to put back
            else:
                for k, v in run.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


def failed_invocation(
    c: Consumer, context: LambdaContext, event: Any, error: Exception, tries: int, at: str
) -> list[tuple[str, str, dict[str, tuple[str, str]]]]:
    """What Lambda sends when an asynchronous invocation failed its last try, as (queue, body, message attributes): the
    event to the dead-letter queue, the invocation record to the on-failure destination. Fields and the example they
    follow: https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-retain-records.html"""
    out: list[tuple[str, str, dict[str, tuple[str, str]]]] = []
    if c.dead_letter is not None:
        first_kb = str(error).encode()[:1024].decode(errors="ignore")
        attributes = {
            "RequestID": ("String", context.aws_request_id),
            "ErrorCode": ("Number", "200"),
            "ErrorMessage": ("String", first_kb),
        }
        out.append((c.dead_letter, json.dumps(event), attributes))
    if c.on_failure is not None:
        record = {
            "version": "1.0",
            "timestamp": at,
            "requestContext": {
                "requestId": context.aws_request_id,
                "functionArn": f"{context.invoked_function_arn}:{context.function_version}",
                "condition": "RetriesExhausted",
                "approximateInvokeCount": tries,
            },
            "requestPayload": event,
            "responseContext": {
                "statusCode": 200,
                "executedVersion": context.function_version,
                "functionError": "Unhandled",
            },
            "responsePayload": {"errorMessage": str(error), "errorType": type(error).__name__},
        }
        out.append((c.on_failure, json.dumps(record), {}))
    return out
