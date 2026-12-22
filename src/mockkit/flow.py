"""The parts of a flow that know nothing of a story: a consumer and its settings, and what the Lambda runtime gives a
function while it runs (the context object and the environment). story.py delivers the messages."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any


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
