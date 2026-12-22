"""Design D: "FIFO: a failed message blocks its group; `SequenceNumber` and dedup are present".

Rules: "When a message with a message group ID is in-flight, subsequent messages in that group are not made available
until the in-flight message is either deleted or the visibility timeout expires"
(https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html); messages with
a known deduplication id "are accepted successfully but aren't delivered during the 5-minute deduplication interval"
(https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html)."""

import hashlib

import boto3
import pytest
from flow_helper import Flow, R, attributes

from mockkit import MockError


def fails_first(times=1):
    seen = []

    def handler(event, context):
        seen.append(1)
        if len(seen) <= times:
            raise RuntimeError("boom")

    return handler


def test_a_failed_batch_comes_back_before_later_messages_of_its_group():
    with Flow("orders.fifo", batch_size=2) as f:
        f.on(fails_first())
        f.send("m0", "m1", "m2", "m3", MessageGroupId="g")
    assert f.calls == [["m0", "m1"], ["m0", "m1"], ["m2", "m3"]]


def test_other_groups_go_on_while_a_group_is_blocked():
    def handler(event, context):
        if event["Records"][0]["body"] == "a0":
            raise RuntimeError("poison")

    with Flow("orders.fifo", batch_size=1, max_receive_count=2, dead_letter="dlq.fifo") as f:
        f.on(handler)

        def place():
            for body in ("a0", "a1", "b0"):
                f._send([body], {"MessageGroupId": body[0]})

        f.story.when("orders are placed", place)
    assert f.calls == [["a0"], ["b0"], ["a0"], ["a1"]]
    assert f.story.dead_letters("dlq.fifo") == ["a0"]


def test_a_hidden_message_blocks_its_group_until_the_clock_gets_there():
    with Flow("orders.fifo", batch_size=1, visibility_timeout=30) as f:
        f.on(fails_first())
        f.send("m0", "m1", MessageGroupId="g")
        assert f.calls == [["m0"]]
        f.clock.advance(seconds=30)
    assert f.calls == [["m0"], ["m0"], ["m1"]]


def test_a_message_sent_by_the_handler_to_its_own_group_waits_for_the_running_one():
    order = []

    def handler(event, context):
        body = event["Records"][0]["body"]
        order.append(f"{body} starts")
        if body == "m0":
            f._send(["m1"], {"MessageGroupId": "g"})
        order.append(f"{body} ends")

    with Flow("orders.fifo", batch_size=1, delivery="at_once") as f:
        f.on(handler)
        f.send("m0", MessageGroupId="g")
    assert order == ["m0 starts", "m0 ends", "m1 starts", "m1 ends"]


def test_records_carry_rising_sequence_numbers_and_the_deduplication_id():
    with Flow("orders.fifo", batch_size=10) as f:
        f.on()
        f.send("a", "b", "c", MessageGroupId="g")
    numbers = attributes(f.events[0], "SequenceNumber")
    assert numbers == sorted(numbers) and len(set(numbers)) == 3 and all(len(n) == 20 for n in numbers)
    # no MessageDeduplicationId and the send succeeded: the queue has ContentBasedDeduplication, a SHA-256 of the body
    assert attributes(f.events[0], "MessageDeduplicationId")[0] == hashlib.sha256(b"a").hexdigest()


def test_a_standard_queue_has_no_sequence_number():
    with Flow(batch_size=10) as f:
        f.on()
        f.send("a", MessageGroupId="tenant-1")  # fair queues: a group id on a standard queue
    assert "SequenceNumber" not in f.events[0]["Records"][0]["attributes"]


@pytest.mark.parametrize("options", [{}, {"batch_size": 10}], ids=["plain", "poller"])
@pytest.mark.parametrize("moto", [(), ("sqs",)], ids=["stubs", "moto"])
def test_the_same_deduplication_id_is_delivered_once_in_five_minutes_of_the_clock(moto, options):
    with Flow("orders.fifo", moto=moto) as f:
        f.on(**options)
        for wait in (0, 299, 1):  # the third send is five minutes after the first
            f.clock.advance(seconds=wait)
            f.send("same", MessageGroupId="g", MessageDeduplicationId="d-1")
        f.story.check_flow()
        assert f.calls == [["same"], ["same"]]
        if moto:
            assert f.in_moto() == []  # nothing is left behind, the duplicate neither


def test_the_same_body_is_a_duplicate_with_content_based_deduplication():
    with Flow("orders.fifo", batch_size=10) as f:
        f.on()
        f.send("same", "other", "same", MessageGroupId="g")
    assert f.calls == [["same", "other"]]


def test_a_standard_queue_has_no_deduplication():
    with Flow(batch_size=10) as f:
        f.on()
        f.send("same", "same")
    assert f.calls == [["same", "same"]]


def test_reporting_a_failure_but_not_the_later_messages_of_its_group_is_an_error():
    """ "your function should stop processing messages after the first failure and return all failed and unprocessed
    messages in batchItemFailures" (services-sqs-errorhandling.html)."""

    def only_the_failed_one(event, context):
        return {"batchItemFailures": [{"itemIdentifier": event["Records"][1]["messageId"]}]}

    with Flow("orders.fifo", report_batch_item_failures=True) as f:
        f.on(only_the_failed_one)
        with pytest.raises(MockError, match="'m-2'.*but not 'm-3'.*MessageGroupId 'g'.*return .* all later"):
            f.send("m0", "m1", "m2", MessageGroupId="g")


def test_stopping_at_the_first_failure_keeps_the_order():
    def handler(event, context):
        records = event["Records"]
        if len(f.calls) == 1:
            return {"batchItemFailures": [{"itemIdentifier": r["messageId"]} for r in records[1:]]}

    with Flow("orders.fifo", report_batch_item_failures=True, batch_size=3) as f:
        f.on(handler)
        f.send("m0", "m1", "m2", "m3", MessageGroupId="g")
    assert f.calls == [["m0", "m1", "m2"], ["m1", "m2", "m3"]]


def test_twice_repeats_a_batch_before_the_group_goes_on():
    with Flow("orders.fifo", batch_size=1, delivery="twice") as f:
        f.on()
        f.send("m0", "m1", MessageGroupId="g")
    assert f.calls == [["m0"], ["m0"], ["m1"], ["m1"]]


def test_manual_says_when_a_group_is_held():
    with Flow("orders.fifo", batch_size=1, delivery="manual", visibility_timeout=30) as f:
        f.on(fails_first())
        f.send("m0", "m1", MessageGroupId="g")
        f.story.deliver("orders.fifo")
        with pytest.raises(AssertionError, match="earlier message of its MessageGroupId"):
            f.story.deliver("orders.fifo")


def test_a_dead_letter_queue_is_of_the_same_kind():
    """ "The dead-letter queue of a FIFO queue must also be a FIFO queue" and the other way round (API_CreateQueue)."""
    for queue, dlq in (("orders.fifo", "dlq"), ("orders", "dlq.fifo")):
        with Flow(queue) as f, pytest.raises(ValueError, match="FIFO"):
            f.on(dead_letter=dlq, max_receive_count=2)


def test_the_enqueue_time_resets_in_a_fifo_dead_letter_queue_and_stays_in_a_standard_one():
    """https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html"""
    for queue, dlq, want in (("orders.fifo", "dlq.fifo", "10000"), ("orders", "dlq", "0")):
        dead = []
        with Flow(queue, batch_size=1, max_receive_count=1, dead_letter=dlq, timeout=5) as f:
            f.on(lambda event, context: f.clock.advance(seconds=10) and None)  # noqa: B023
            f.story.on(dlq, "someone looks", lambda e, c: dead.append(e["Records"][0]["attributes"]))  # noqa: B023
            f.send("m0", MessageGroupId="g")
        assert dead[0]["SentTimestamp"] == want


def test_a_fifo_topic_is_not_a_fifo_queue():
    with Flow() as f:
        f.on(source="sns:notes.fifo")
        arn = f"arn:aws:sns:{R}:123456789012:notes.fifo"
        sns = boto3.client("sns", region_name=R)
        f.story.when("a note is sent", sns.publish, TopicArn=arn, Message="hi", MessageGroupId="g")
        f.story.check_flow()
    assert len(f.events) == 1
