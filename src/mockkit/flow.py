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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .events import Message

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
    runtime: bool = False  # the handler gets a context object and Lambda's environment
    retries: int = 0  # asynchronous sources: extra tries for a failing function (AWS makes up to 2)
    retry_waits: bool = False  # the tries wait on the clock as long as AWS does (ASYNC_WAITS)
    on_failure: str | None = None  # a queue: the on-failure destination; `dead_letter` is the function's own queue
    delay_seconds: int | None = None  # the queue's DelaySeconds
    visibility_timeout: int | None = None  # None: a returned message is visible again at once
    in_flight: list[Message] = field(default_factory=list)


def check_seconds(name: str, value: float | None, most: int) -> None:
    if value is not None and not 0 <= value <= most:
        raise ValueError(f"{name} must be 0 to {most} seconds, not {value}")


class Waiting:
    """Messages on their way to a consumer: the visible ones in the order they are handed over, and the ones hidden
    until a clock time (a delay, a visibility timeout). A message of a FIFO group waits for every earlier one of its
    group: the group's messages stay in the order they were sent."""

    def __init__(self) -> None:
        self.visible: list[tuple[Message, Consumer]] = []
        self.hidden: list[tuple[Message, Consumer]] = []

    def add(self, m: Message, c: Consumer, now: float) -> None:
        if m.visible_at > now:
            self.hidden.append((m, c))
            return
        behind = [x for x in self.visible if _same_group(x, (m, c)) and x[0].group > m.group]
        self.visible = [x for x in self.visible if x not in behind] + [(m, c)] + behind

    def remove(self, m: Message, c: Consumer) -> bool:
        """The message leaves the queue to be handled; False when it was not there."""
        before = len(self.visible) + len(self.hidden)
        self.visible = [x for x in self.visible if x != (m, c)]
        self.hidden = [x for x in self.hidden if x != (m, c)]
        return len(self.visible) + len(self.hidden) < before

    def release(self, now: float) -> bool:
        """The clock moved: messages whose time has come are visible, the earliest first. True when there were any."""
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
        return next((x for x in self.visible if (only is None or x[1] is only) and not self.blocked(*x)), None)

    def take(self, c: Consumer, most: int) -> list[Message]:
        """A batch: up to `most` messages for this consumer leave the queue."""
        batch = [m for m, mc in self.visible if mc is c and not self.blocked(m, mc)][:most]
        self.visible = [x for x in self.visible if x[0] not in batch]
        return batch


def _same_group(a: tuple[Message, Consumer], b: tuple[Message, Consumer]) -> bool:
    return a[1] is b[1] and a[0].fifo_group is not None and a[0].fifo_group == b[0].fifo_group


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


@contextmanager
def lambda_env(context: LambdaContext, region: str) -> Iterator[None]:
    """The variables Lambda defines, while the handler runs; the old values are back after."""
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
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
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
