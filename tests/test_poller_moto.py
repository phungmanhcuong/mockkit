"""Design D with moto holding the queue: "Handler returns normally: the batch is deleted from the queue (also from the
moto queue when moto holds it)", and the event's receipt handle is one SQS accepts (gap C5)."""

import boto3
import pytest
from flow_helper import Flow, R

BOTH = pytest.mark.parametrize("options", [{}, {"batch_size": 10}], ids=["plain", "poller"])


@BOTH
@pytest.mark.parametrize("queue", ["orders", "orders.fifo"])
def test_a_handled_message_is_deleted_from_the_moto_queue(options, queue):
    during = []

    def handler(event, context):
        during.append(f.sqs.receive_message(QueueUrl=f.url).get("Messages", []))

    fifo = {"MessageGroupId": "g", "MessageDeduplicationId": "d"} if queue.endswith(".fifo") else {}
    with Flow(queue, moto=["sqs"]) as f:
        f.on(handler, **options)
        f.send("a", **fifo)
        assert f.in_moto() == []
    assert during == [[]]  # in flight: nobody else gets it while the handler runs


@BOTH
@pytest.mark.parametrize("delivery", ["after", "at_once", "twice"])
def test_a_handler_that_deletes_the_message_itself_works(options, delivery):
    def handler(event, context):
        for r in event["Records"]:
            f.sqs.delete_message(QueueUrl=f.url, ReceiptHandle=r["receiptHandle"])

    with Flow(moto=["sqs"], delivery=delivery) as f:
        f.on(handler, **options)
        f.send("a", "b")
        f.story.check_results()
        f.story.check_flow()
        assert f.in_moto() == []


@pytest.mark.parametrize("moto", [(), ("sqs",)], ids=["stubs", "moto"])
@pytest.mark.parametrize("batch", [False, True], ids=["DeleteMessage", "DeleteMessageBatch"])
def test_a_message_the_handler_deleted_does_not_come_back_when_it_fails(moto, batch):
    def handler(event, context):
        handle = event["Records"][0]["receiptHandle"]
        if len(f.calls) == 1:
            if batch:
                f.sqs.delete_message_batch(QueueUrl=f.url, Entries=[{"Id": "1", "ReceiptHandle": handle}])
            else:
                f.sqs.delete_message(QueueUrl=f.url, ReceiptHandle=handle)
            raise RuntimeError("boom")

    with Flow(moto=moto, batch_size=10) as f:
        if not moto:
            op = "DeleteMessageBatch" if batch else "DeleteMessage"
            answer = {"Successful": [{"Id": "1"}], "Failed": []} if batch else {}
            f.kit.load_doc({"aws": [{"service": "sqs", "operation": op, "response": answer}]})
        f.on(handler)
        f.send("a", "b")
    assert f.calls == [["a", "b"], ["b"]]


def test_a_failed_message_is_visible_again_in_the_moto_queue():
    def handler(event, context):
        raise RuntimeError("boom")

    with Flow(moto=["sqs"], delivery="manual", batch_size=10) as f:
        f.on(handler)
        f.send("a")
        f.story.deliver("orders")
        (message,) = f.sqs.receive_message(QueueUrl=f.url, AttributeNames=["All"])["Messages"]
        assert (message["Body"], message["Attributes"]["ApproximateReceiveCount"]) == ("a", "2")


def test_a_dead_letter_moves_to_the_moto_queue_and_leaves_it_when_handled():
    def handler(event, context):
        raise RuntimeError("boom")

    with Flow(moto=["sqs"], max_receive_count=2, dead_letter="dlq") as f:
        dlq = f.kit.queue("dlq", region=R)
        f.on(handler)
        f.send("a")
        assert f.in_moto() == []
        (message,) = f.sqs.receive_message(QueueUrl=dlq, VisibilityTimeout=0)["Messages"]
        assert message["Body"] == "a"
    with Flow(moto=["sqs"], max_receive_count=2, dead_letter="dlq") as f:
        dlq = f.kit.queue("dlq", region=R)
        f.on(handler)
        f.story.on("dlq", "someone looks", lambda event, context: None)
        f.send("a")
        assert "Messages" not in f.sqs.receive_message(QueueUrl=dlq)


def test_a_queue_moto_does_not_hold_still_flows():
    """A stub in front of moto answers the send: moto never saw the message."""
    with Flow(moto=["sqs"], batch_size=10) as f:
        f.kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": {"MessageId": "stub-1"}}]})
        f.on()
        f.send("a")
        boto3.client("sqs", region_name=R).get_queue_attributes(QueueUrl=f.url)
    assert f.calls == [["a"]]
    assert f.events[0]["Records"][0]["receiptHandle"].startswith("mockkit-receipt-")


def test_a_plain_consumer_that_fails_leaves_the_message_in_the_queue():
    def handler(event, context):
        raise RuntimeError("boom")

    with Flow(moto=["sqs"]) as f:
        f.on(handler)
        with pytest.raises(RuntimeError, match="boom"):
            f.send("a")
        assert f.in_moto() == ["a"]
