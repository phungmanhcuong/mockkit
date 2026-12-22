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


def move(m: Message, dead_letter: str) -> None:
    """To the dead-letter queue, if moto has it."""
    queue, held = _held(m)
    target = _queue(m, dead_letter)
    if held is not None:
        give_back(m)
        queue._messages.remove(held)
        if target is not None:
            held.approximate_receive_count = 0
            target._messages.append(held)


def put(m: Message) -> None:
    """A message Lambda sends itself arrives in its queue, if moto has it."""
    queue = _queue(m)
    if queue is None:
        return
    from moto.sqs.models import Message as Held

    held = Held(m.record["messageId"], m.preview)
    held.message_attributes = {
        k: {"DataType": a["dataType"], "StringValue": a["stringValue"]}
        for k, a in m.record["messageAttributes"].items()
    }
    held.mark_sent()
    queue._messages.append(held)
