"""Service simulators under mockkit, instead of moto: aws-dynamodb-simulator, -sqs-, -sns- and -s3-.

They keep state too, and what they answer was recorded on AWS (for SNS: see docs/simulators.md). A stub still comes
first, then the simulator. Each has a `Simulator` whose `_answer(model, params, context)` is a botocore `before-call`
handler; mockkit calls it from its own handler, so stubs, permissions, limits, weather and the call list work as with
moto."""

from __future__ import annotations

import importlib
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from .clock import Clock
from .spec import MockError

# service -> (package, distribution, the context key where its handler looks for the request)
KNOWN = {
    "dynamodb": ("dynamodb_simulator", "aws-dynamodb-simulator", "dynamodb_simulator_params"),
    "s3": ("s3_simulator", "aws-s3-simulator", "s3_simulator_params"),
    "sns": ("sns_simulator", "aws-sns-simulator", "sns_simulator_params"),
    "sqs": ("sqs_simulator", "aws-sqs-simulator", "sqs_simulator_params"),
}
ALSO = {"dynamodbstreams": "dynamodb"}  # one simulator answers both


class SimClock:
    """`kit.clock` as the simulators read it: the time a test set, or the real time and what the test moved it."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def now(self) -> float:
        at = self._clock.timestamp()
        return at if self._clock.is_frozen or at > 1e9 else time.time() + self._clock.elapsed()

    def advance(self, seconds: float) -> None:
        self._clock.advance(seconds=seconds)

    def __call__(self) -> datetime:
        return datetime.fromtimestamp(self.now(), timezone.utc)


def start(services: Iterable[str], clock: Clock) -> dict[str, Any]:
    """service -> its simulator, empty. SNS delivers to the queues of the SQS simulator, so that one is first."""
    out: dict[str, Any] = {}
    for service in sorted(services, key=lambda s: s == "sns"):
        if service not in KNOWN:
            raise MockError(f"simulators=[{service!r}]: there are simulators for {sorted(KNOWN)}; use moto=[...] here")
        package, name, _ = KNOWN[service]
        try:
            more = {"sqs": out.get("sqs")} if service == "sns" else {}
            made = importlib.import_module(package).Simulator(clock=SimClock(clock), **more)
        except ImportError:
            raise MockError(f"simulators=[{service!r}]: {name} is not installed; install mockkit[simulators]") from None
        out[service] = made
    return out


def of(running: dict[str, Any], service: str) -> Any:
    return running.get(ALSO.get(service, service))


def answer(mock: Any, service: str, model: Any, params: dict, context: dict) -> Any:
    """What the simulator answers: the HTTP response and the parsed answer, as a `before-call` handler returns them."""
    simulator = of(mock.simulators, service)
    context[KNOWN[ALSO.get(service, service)][2]] = context.get("mockkit_params", {})
    try:
        if service == "sns":  # its handler would also do the client's retries; mockkit does them (aws._respond)
            with simulator._lock:
                return simulator._answer_locked(model, params, context)
        return simulator._answer(model, params, context)
    except NotImplementedError as e:
        raise MockError(f"{e} (simulators=[...]); write a stub for this call, or use moto=[{service!r}]") from None
