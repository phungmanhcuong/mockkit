"""The moto queue behind a flow's message: received while the handler has it, deleted once it is handled, visible again
when it comes back. Lambda does this to the real queue ("When your function successfully processes a batch, Lambda
deletes its messages from the queue", https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html).

moto's client calls hand out any message, so the one message is reached through moto's own queue object. Every function
does nothing for a message moto does not hold (another service, or a stub answered the send)."""

from __future__ import annotations

from typing import Any

from .events import Message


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


def new(names: list[str]) -> list[tuple[Any, Any]]:
    """The messages in the queues of these names, in any account and Region, that no flow has seen: (queue, message).
    A message carries the queue it was seen in, so one that somebody moves to another queue is new there."""
    from moto.sqs.models import sqs_backends

    regions = [backend for account in list(sqs_backends.values()) for backend in list(account.values())]
    queues = [backend.queues[name] for backend in regions for name in names if name in backend.queues]
    held: list[tuple[Any, Any]] = [(q, x) for q in queues for x in list(q._messages)]
    found = [(q, x) for q, x in held if getattr(x, "mockkit_seen", None) != q.queue_arn]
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
    """The message is in flight; returns its new receipt handle (the last one if it was deleted, "" if never held)."""
    queue, held = _held(m)
    if held is None:
        return m.receipt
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
