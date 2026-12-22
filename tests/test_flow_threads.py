"""A producer that sends from a thread pool: every message stays in the flow (`flow.Waiting`). The other thread comes in
at the one moment that matters, by a list that stops there, so the test does not depend on how the threads run."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from flow_helper import Flow

from mockkit.events import Message
from mockkit.flow import Consumer, Waiting


class Stopping(list):
    """A list that lets the other thread in when it was read for the `turn`th time, and waits a moment for it."""

    def __init__(self, items, turn, other):
        super().__init__(items)
        self.left, self.other, self.stopped = turn, other, False

    def __iter__(self):
        yield from list.__iter__(self)
        self.left -= 1
        if self.left == 0:
            self.stopped = True
            self.other.start()
            self.other.join(0.3)  # behind a lock it cannot finish now, and this thread goes on


@pytest.mark.parametrize(
    "work, side, turn, gone",
    [
        (lambda w, m, c: w.add(Message("sqs:q", {}, "mine"), c, 0), "visible", 2, []),
        (lambda w, m, c: w.remove(m, c), "visible", 1, ["old"]),
        (lambda w, m, c: w.remove(m, c), "hidden", 1, ["old"]),
        (lambda w, m, c: w.take(c, 1), "visible", 2, ["old"]),
        (lambda w, m, c: w.release(5), "hidden", 2, []),
        (lambda w, m, c: w.swap((m, c), w.visible[1]), "visible", 1, []),
        (lambda w, m, c: w.put_first([Message("sqs:q", {}, "mine")], c), "visible", 1, []),
    ],
    ids=["add", "remove", "remove-hidden", "take", "release", "swap", "put_first"],
)
def test_a_message_sent_while_another_thread_changes_the_list_is_kept(work, side, turn, gone):
    waiting, c = Waiting(), Consumer("sqs:q", "works", print)
    at = 5.0 if side == "hidden" else 0.0
    old, second = (Message("sqs:q", {}, text, visible_at=at) for text in ("old", "second"))
    sent = Message("sqs:q", {}, "sent", visible_at=9.0 if side == "hidden" else 0.0)
    other = threading.Thread(target=lambda: waiting.add(sent, c, 0))
    slow = Stopping([(old, c), (second, c)], turn, other)
    setattr(waiting, side, slow)
    work(waiting, old, c)
    assert slow.stopped
    other.join(5)
    left = [m.preview for m, _ in waiting.visible + waiting.hidden]
    assert "sent" in left and set(left) >= {"old", "second"} - set(gone)
    assert len(left) == len(set(left))


@pytest.mark.parametrize("queue", ["orders", "orders.fifo"])
def test_two_threads_that_hand_over_at_once_share_the_messages(queue):
    """Both see a waiting message, one takes the batch with both: the other finds nothing, and that is no error."""
    both = threading.Barrier(2)
    fifo = {"MessageGroupId": "g"} if queue.endswith(".fifo") else {}
    with Flow(queue, delivery="at_once", batch_size=10) as f:
        f.on()
        f.sqs  # noqa: B018 - boto3's default session is made in one thread
        after = f.story._waiting.next

        def next_(only=None):
            item = after(only)
            if item is not None:
                try:
                    both.wait(1)
                except threading.BrokenBarrierError:
                    pass  # the messages of a round after the first
            return item

        f.story._waiting.next = next_

        def place():
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda body: f._send([body], fifo), ["a", "b"]))

        f.story.when("orders are placed", place)
        f.story.check_flow()
    assert sorted(body for call in f.calls for body in call) == ["a", "b"]


def test_a_fifo_batch_blocks_its_group_from_the_moment_it_is_taken():
    waiting, c = Waiting(), Consumer("sqs:q.fifo", "works", print)
    first, second = (
        Message("sqs:q.fifo", {"Records": [{"attributes": {"MessageGroupId": "g"}}]}, text, group=n)
        for n, text in enumerate(("first", "second"))
    )
    waiting.add(first, c, 0)
    waiting.add(second, c, 0)
    assert waiting.take(c, 1) == [first]
    assert waiting.next() is None
    waiting.done([first], c)
    assert waiting.next() == (second, c)


def test_a_deduplication_id_sent_by_two_threads_is_delivered_once():
    class Slow(dict):
        def get(self, *args):
            found = super().get(*args)
            other.start()
            other.join(0.3)
            return found

    with Flow("orders.fifo") as f:
        f.on()
        params = {"MessageGroupId": "g", "MessageDeduplicationId": "d"}
        f.sqs  # noqa: B018
        slow = f.story._deduplicated = Slow()
        other = threading.Thread(target=lambda: (setattr(Slow, "get", dict.get), f._send(["same"], params)))
        f.send("same", **params)
        other.join(5)
        f.story._after_when()
    assert slow and f.calls == [["same"]]
