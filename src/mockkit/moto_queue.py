"""The moto queue behind a flow's message: received while the handler has it, deleted once it is handled, visible again
when it comes back. Lambda does this to the real queue ("When your function successfully processes a batch, Lambda
deletes its messages from the queue", https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html).

moto's client calls hand out any message, so the one message is reached through moto's own queue object. Every function
does nothing for a message moto does not hold (another service, or a stub answered the send)."""

from __future__ import annotations

from typing import Any

from .events import Message
from .spec import MockError


def _queue(m: Message, name: str | None = None) -> Any:
    from moto.sqs.models import sqs_backends

    if not m.record:
        return None
    _, _, _, region, account, own = m.record["eventSourceARN"].split(":", 5)
    return sqs_backends[account][region].queues.get(name or own)


def _held(m: Message) -> tuple[Any, Any]:
    queue = _queue(m)
    found = [x for x in queue._messages if x.id == m.record["messageId"]] if queue is not None else []
    return (queue, found[0]) if found else (None, None)


def new(wanted: list[tuple[str, str | None]]) -> list[tuple[Any, Any]]:
    """The messages no flow has seen, as (queue, message), in the `wanted` queues: (name, ARN). Without an ARN it is the
    only queue of that name in any account and Region; if there are two, the consumer has to say which.
    A message carries the queue it was seen in, so one that somebody moves to another queue is new there."""
    from moto.sqs.models import sqs_backends

    regions = [backend for account in list(sqs_backends.values()) for backend in list(account.values())]
    named = [(name, arn, [b.queues[name] for b in regions if name in b.queues]) for name, arn in wanted]
    queues = [q for _, arn, found in named for q in found if arn in (None, q.queue_arn)]
    held: list[tuple[Any, Any]] = [(q, x) for q in queues for x in list(q._messages)]
    found = [(q, x) for q, x in held if getattr(x, "mockkit_seen", None) != q.queue_arn]
    for name, arn, same in named:
        if arn is None and len(same) > 1 and any(q in same for q, _ in found):
            arns = [q.queue_arn for q in same]
            raise MockError(
                f"moto holds {len(same)} queues with the name {name!r}: {', '.join(arns)}. A function reads one queue: "
                f"say which one with story.on({arns[0]!r}, ...)"
            )
    for queue, x in found:
        x.mockkit_seen = queue.queue_arn
    return found


def holds(m: Message) -> bool:
    return _held(m)[1] is not None


def redrive(m: Message) -> tuple[str, int] | None:
    """The queue's RedrivePolicy: the name of its dead-letter queue and maxReceiveCount."""
    queue = _queue(m)
    policy = getattr(queue, "redrive_policy", None)
    return (policy["deadLetterTargetArn"].rsplit(":", 1)[-1], int(policy["maxReceiveCount"])) if policy else None


def visibility_timeout(m: Message) -> int:
    """The VisibilityTimeout given to `mockkit.queue`. SQS's own default (30) does not hold a message back in a flow."""
    return int(getattr(_queue(m), "mockkit_visibility", None) or 0)


def delay_seconds(m: Message) -> int:
    """The queue attribute DelaySeconds."""
    queue = _queue(m)
    return int(queue.delay_seconds) if queue is not None else 0


def receive(m: Message) -> str:
    """The message is in flight; returns its new receipt handle ("" if moto never held it). A message that was deleted
    and is delivered once more is a second copy in the queue: "you might get that message copy again when you receive
    messages" (https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues-at-least-once-delivery.html).
    So its new handle works, and it stays in the queue if this delivery fails."""
    queue, held = _held(m)
    if held is None:
        queue = _queue(m)
        if queue is None or m.held is None:
            return m.receipt
        held = m.held
        queue._messages.append(held)
    m.held = held
    queue.pending_messages.add(held)
    held.mark_received(visibility_timeout=queue.visibility_timeout)
    return str(held.receipt_handle)


def give_back(m: Message) -> None:
    """Visible again for anyone who reads the queue."""
    queue, held = _held(m)
    if held is not None:
        held.change_visibility(0)
        queue.pending_messages.discard(held)


def delete(m: Message) -> None:
    queue, held = _held(m)
    if held is not None:
        queue.pending_messages.discard(held)
        queue.deleted_messages.update(held.all_receipt_handles)  # deleting it again is no error, as on AWS
        queue._messages.remove(held)


def move(m: Message, dead_letter: str) -> bool:
    """To the dead-letter queue, if moto has it. The flow hands it to that queue's consumer itself, so it is seen."""
    queue, held = _held(m)
    target = _queue(m, dead_letter)
    if held is not None:
        give_back(m)
        queue._messages.remove(held)
        if target is not None:
            held.approximate_receive_count = 0
            held.mockkit_seen = target.queue_arn
            target._messages.append(held)
    return held is not None and target is not None


def put(m: Message) -> None:
    """A message Lambda sends itself arrives in its queue, if moto has it."""
    queue = _queue(m)
    if queue is None:
        return
    from moto.sqs.models import Message as Held

    held: Any = Held(m.record["messageId"], m.preview)
    held.message_attributes = {
        k: {"DataType": a["dataType"], "StringValue": a["stringValue"]}
        for k, a in m.record["messageAttributes"].items()
    }
    held.mark_sent()
    held.mockkit_seen = queue.queue_arn
    queue._messages.append(held)
