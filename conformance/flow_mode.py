"""Flow mode (`mockkit-flow`): the case body with a `story.on` consumer in front of the queue.

The rules here are about delivery: what a consumer is handed, how often, in what order. The body talks to boto3 and
polls with `receive_message`; in a flow, mockkit hands the messages to a function instead. The two meet like this:

* the queue a case reads gets a consumer that forwards each record's body to a second queue, in the order it came;
* `receive_message` on the first queue delivers what is waiting and reads the second one, so the body, unchanged,
  sees exactly what the consumer was handed;
* a sleep or a long poll in the body moves `kit.clock`.

Where the consumer has to do something a forwarder cannot (fail, so that the message comes back), `@flow(rule)` gives
another body with the same observations. The Lambda cases need neither: their function is the consumer."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest import mock

from .framework import FLOW, REGION, RESOURCES, MotoTarget, _queue
from .resources import Function, Poller

BODIES: dict[str, Callable[..., None]] = {}


def flow(rule: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """A flow's way to see what the case `rule` observes. Outside the case, so the hash of its body stays."""

    def register(fn: Callable[..., None]) -> Callable[..., None]:
        BODIES[rule] = fn
        return fn

    return register


def queue_name(url: str) -> str:
    return url.rsplit("/", 1)[-1]


class FlowTarget(MotoTarget):
    """moto holds the queues and topics; a `Story` delivers."""

    name = FLOW

    def __init__(self, services: list[str], forward: bool = True) -> None:
        super().__init__(sorted({"sqs", *services} - {"lambda"}))
        from pathlib import Path

        from mockkit.story import Story

        self.story = Story(self.kit, Path("."), Path("."))
        self.forward = forward  # False: the body brings its own consumer
        self.handed: dict[str, str] = {}  # queue URL -> URL of the queue that holds what its consumer was handed
        clock = self.kit.clock
        self.sleep = mock.patch("time.sleep", lambda seconds: clock.advance(seconds=seconds))
        self.sleep.start()

    def deliver(self, seconds: float = 0) -> None:
        """Everything waiting is handed over; then again after `seconds` on the clock."""
        self.story.when("messages are delivered", lambda: None)
        if seconds:
            self.kit.clock.advance(seconds=seconds)
            self.story.when("time has passed", lambda: None)

    def client(self, service: str, region: str = REGION) -> Any:
        client = super().client(service, region)
        if service == "sqs":

            def before_receive(params: dict[str, Any], **_: Any) -> None:
                self.deliver(params.pop("WaitTimeSeconds", 0))
                params["QueueUrl"] = self.handed.get(params["QueueUrl"], params["QueueUrl"])

            client.meta.events.register_first("before-parameter-build.sqs.ReceiveMessage", before_receive)
        return client

    def watch(self, queue: str) -> None:
        """Put the forwarding consumer on a queue."""
        sqs = super().client("sqs")
        self.handed[queue] = _queue(self)

        def forward(event: dict[str, Any], context: Any) -> None:
            for r in event["Records"]:
                sqs.send_message(QueueUrl=self.handed[queue], MessageBody=r["body"])

        self.story.on(queue_name(queue), "a consumer takes the messages", forward, batch_size=10)

    def resource(self, need: str) -> Any:
        if need in ("poller", "partial_poller"):
            return self._poller(need == "partial_poller")
        made = RESOURCES[need][0](self)
        if self.forward:
            self.watch(made if isinstance(made, str) else made.queue)
        return made

    def _poller(self, report_failures: bool) -> Poller:
        """The function of the Lambda cases as a flow's consumer, with the options of its event source mapping."""
        from .functions import probe

        poller = Poller(_queue(self), _queue(self), Function(self.unique()))
        self.story.on(
            queue_name(poller.source),
            "the function handles a batch",
            probe.handler,
            batch_size=10,
            report_batch_item_failures=report_failures,
            timeout=poller.function.timeout,
            function_name=poller.function.name,
        )
        return poller

    def close(self) -> None:
        self.sleep.stop()
        super().close()


def flow_target(rule: str, services: list[str]) -> FlowTarget:
    return FlowTarget(services, forward=rule not in BODIES)


def _receives(event: dict[str, Any]) -> list[str]:
    return [r["attributes"]["ApproximateReceiveCount"] for r in event["Records"]]


@flow("sqs.visibility.message-returns")
def failed_message_returns(target: FlowTarget, observe: Any, queue: str) -> None:
    """The consumer fails once: that is how a flow does not delete a message."""
    handed: list[list[str]] = []

    def fails_once(event: dict[str, Any], context: Any) -> None:
        handed.append(_receives(event))
        if len(handed) == 1:
            raise RuntimeError("not handled")

    target.story.on(queue_name(queue), "a consumer fails once", fails_once, batch_size=1, visibility_timeout=30)
    target.client("sqs").send_message(QueueUrl=queue, MessageBody="v")
    target.deliver()
    observe.value("first_receive", len(handed[0]) if handed else 0)
    observe.value("second_receive_at_once", len(handed) - 1)  # before the clock moved
    target.deliver(seconds=60)  # past the default visibility timeout of 30 s
    observe.value("after_timeout", len(handed) - 1)
    observe.value("receive_count", handed[-1][0] if handed else None)


@flow("sqs.dead-letter.after-max-receive")
def poison_message(target: FlowTarget, observe: Any, dead_letter: Any) -> None:
    """The consumer always fails; the options say what the queue's redrive policy says (2 receives)."""
    handed: list[list[str]] = []

    def always_fails(event: dict[str, Any], context: Any) -> None:
        handed.append(_receives(event))
        raise RuntimeError("poison")

    dlq = queue_name(dead_letter.topic)
    target.story.on(
        queue_name(dead_letter.queue),
        "a consumer fails",
        always_fails,
        batch_size=1,
        max_receive_count=2,
        dead_letter=dlq,
    )
    target.client("sqs").send_message(QueueUrl=dead_letter.queue, MessageBody="poison")
    for _ in range(3):
        target.deliver(seconds=60)
    observe.value("main_receives", handed + [[]] * (3 - len(handed)))  # the case polls three times
    observe.value("in_dead_letter_queue", target.story.dead_letters(dlq))


@flow("sqs.fifo.group-blocked-while-in-flight")
def failed_message_blocks_its_group(target: FlowTarget, observe: Any, fifo_queue: str) -> None:
    """g1 fails once, so it stays in flight between its first and its second delivery."""
    handed: list[str] = []

    def g1_fails_once(event: dict[str, Any], context: Any) -> None:
        handed.append(event["Records"][0]["body"])
        if handed == ["g1"]:
            raise RuntimeError("not handled")

    target.story.on(queue_name(fifo_queue), "g1 fails once", g1_fails_once, batch_size=1)
    sqs = target.client("sqs")
    for body, group in (("g1", "g"), ("g2", "g"), ("h1", "h")):
        sqs.send_message(QueueUrl=fifo_queue, MessageBody=body, MessageGroupId=group, MessageDeduplicationId=body)
    target.deliver(seconds=60)
    again = len(handed) - handed[::-1].index("g1") - 1
    observe.value("first", handed[:1])
    observe.value("while_g1_is_in_flight", handed[1:again])
    observe.value("after_g1_is_deleted", handed[again + 1 :])
