"""Roadmap 4.3, design E: with moto, the consumer of a queue gets what the queue received, whoever put it there. The
first three tests are the probes X01, N05 and X07 of the review: nothing reached the queue's handler."""

import json

import pytest
from router_helper import Routes, arn

from mockkit import MockError

DELIVERIES = pytest.mark.parametrize("delivery", ["after", "at_once"])


@DELIVERIES
def test_a_message_published_to_a_topic_reaches_the_subscribed_queue_in_an_sns_envelope(delivery):
    with Routes(delivery=delivery) as f:
        f.topic()
        f.queue("pack")
        f.subscribe("sqs", "pack")
        f.on("pack")
        f.on("sns:orders", "direct")  # no function is subscribed: this consumer stands for the topic itself
        f.publish('{"id": 1}', kind="order")
        f.story.check_flow()
        assert sorted(name for name, _ in f.seen) == ["direct", "handler"]
        (record,) = next(e for name, e in f.seen if name == "handler")["Records"]
        assert record["eventSource"] == "aws:sqs"
        envelope = json.loads(record["body"])
        assert (envelope["Type"], envelope["Message"], envelope["TopicArn"]) == (
            "Notification",
            '{"id": 1}',
            arn("sns", "orders"),
        )
        assert envelope["MessageAttributes"] == {"kind": {"Type": "String", "Value": "order"}}
        assert envelope["Timestamp"] == "1970-01-01T00:00:00.000Z"  # the test's clock
        assert f.left_in("pack") == []


def test_raw_delivery_is_the_bare_message_with_its_attributes():
    with Routes() as f:
        f.topic()
        f.queue("pack")
        f.subscribe("sqs", "pack", RawMessageDelivery="true")
        f.on("pack")
        values = {
            "kind": {"DataType": "String", "StringValue": "order"},
            "raw": {"DataType": "Binary", "BinaryValue": b"\x00\x01"},
        }
        sns = f.client("sns")
        f.when(lambda: sns.publish(TopicArn=arn("sns", "orders"), Message="m", MessageAttributes=values))
        (record,) = f.events[0]["Records"]
        assert record["body"] == "m"
        assert record["messageAttributes"]["kind"]["stringValue"] == "order"
        assert record["messageAttributes"]["raw"]["binaryValue"] == "AAE="


@DELIVERIES
def test_an_event_a_rule_matches_reaches_the_queue_and_another_does_not(delivery):
    with Routes(delivery=delivery) as f:
        f.queue("audit")
        f.rule("orders", {"source": ["shop"]}, arn("sqs", "audit"))
        f.on("audit")
        f.on("events:default", "direct")
        f.put_events({"Detail": '{"id": 7}'}, {"Source": "other"})
        f.story.check_flow()
        assert sorted(name for name, _ in f.seen) == ["direct", "direct", "handler"]
        event = json.loads(next(e for name, e in f.seen if name == "handler")["Records"][0]["body"])
        assert (event["source"], event["detail-type"], event["detail"]) == ("shop", "OrderPlaced", {"id": 7})
        assert (event["account"], event["time"]) == ("123456789012", "1970-01-01T00:00:00Z")


def test_an_s3_notification_reaches_the_queue_with_the_event_s3_sends():
    with Routes() as f:
        f.queue("scan")
        f.bucket()
        f.on("scan")
        f.story.given("the bucket tells the queue", run=lambda: f.notify(**to_queue("scan")))
        f.put_object("in/red flower.jpg")
        assert json.loads(f.bodies[0])["Event"] == "s3:TestEvent"  # S3 sends it when the notification is set up
        (record,) = json.loads(f.bodies[1])["Records"]
        assert (record["eventName"], record["eventVersion"]) == ("ObjectCreated:Put", "2.7")
        assert record["s3"]["object"]["key"] == "in/red+flower.jpg"
        assert (record["s3"]["object"]["size"], record["s3"]["configurationId"]) == (5, "scan")
        assert len(f.bodies) == 2


def to_queue(name, **more):
    config = {"Id": name, "QueueArn": arn("sqs", name), "Events": ["s3:ObjectCreated:*"], **more}
    return {"QueueConfigurations": [config]}


@pytest.mark.parametrize("delivery", ["after", "at_once", "manual"])
@pytest.mark.parametrize("options", [{}, {"batch_size": 10}], ids=["direct", "poller"])
def test_a_message_is_delivered_once_and_is_the_queues_own(delivery, options):
    with Routes(delivery=delivery) as f:
        url = f.queue("pack")
        f.on("pack", **options)
        attributes = {"kind": {"DataType": "Binary", "BinaryValue": b"\x00\x01"}}
        sent = f.when(lambda: f.client("sqs").send_message(QueueUrl=url, MessageBody="a", MessageAttributes=attributes))
        if delivery == "manual":
            f.story.deliver("pack")
        f.when(lambda: f.client("sqs").get_queue_url(QueueName="pack"))  # another call: nothing comes again
        assert f.bodies == ["a"]
        (record,) = f.events[0]["Records"]
        assert record["messageId"] == sent.value["MessageId"]
        assert record["messageAttributes"]["kind"]["binaryValue"] == "AAE="
        assert record["attributes"]["SenderId"].startswith("AIDA")
        assert record["eventSourceARN"] == arn("sqs", "pack")


def test_a_message_that_was_in_the_queue_before_the_consumer_is_delivered():
    with Routes() as f:
        url = f.queue("pack")
        f.story.given("an order waits", run=lambda: f.client("sqs").send_message(QueueUrl=url, MessageBody="old"))
        f.on("pack")
        f.when(lambda: None)
        assert f.bodies == ["old"]


def test_a_message_somebody_took_out_of_the_queue_is_not_delivered():
    with Routes(delivery="manual") as f:
        url = f.queue("pack")
        f.on("pack")
        f.when(lambda: f.client("sqs").send_message(QueueUrl=url, MessageBody="a"))
        f.when(lambda: f.client("sqs").purge_queue(QueueUrl=url))
        with pytest.raises(AssertionError, match="0 messages from 'pack' are waiting"):
            f.story.deliver("pack")


def test_a_message_moto_moves_to_the_dead_letter_queue_reaches_its_consumer():
    """The code under test reads the queue itself; SQS moves the message after maxReceiveCount receives."""
    with Routes() as f:
        f.queue("dead")
        policy = json.dumps({"deadLetterTargetArn": arn("sqs", "dead"), "maxReceiveCount": 1})
        url = f.queue("work", RedrivePolicy=policy, VisibilityTimeout="0")
        f.on("dead")
        sqs = f.client("sqs")

        def worker():
            sqs.send_message(QueueUrl=url, MessageBody="poison")
            assert len(sqs.receive_message(QueueUrl=url)["Messages"]) == 1
            assert "Messages" not in sqs.receive_message(QueueUrl=url)

        f.when(worker).value  # noqa: B018
        assert f.bodies == ["poison"]


def test_the_queues_redrive_policy_holds_when_the_consumer_names_none():
    def fails(event, context):
        raise RuntimeError("boom")

    with Routes() as f:
        f.queue("dead")
        policy = json.dumps({"deadLetterTargetArn": arn("sqs", "dead"), "maxReceiveCount": 3})
        url = f.queue("work", RedrivePolicy=policy)
        f.on("work", handler=fails, mode="poller")
        f.when(lambda: f.client("sqs").send_message(QueueUrl=url, MessageBody="poison"))
        counts = [e["Records"][0]["attributes"]["ApproximateReceiveCount"] for e in f.events]
        assert counts == ["1", "2", "3"]
        assert f.story.dead_letters("dead") == f.left_in("dead") == ["poison"]


def test_a_filter_policy_that_does_not_match_delivers_nothing_and_fails_the_test():
    with Routes() as f:
        f.topic()
        f.queue("pack")
        f.subscribe("sqs", "pack", FilterPolicy='{"kind": ["order"]}')
        f.on("pack")
        f.publish("m1", kind="refund")
        assert f.seen == []
        with pytest.raises(MockError) as e:
            f.story.check_flow()
        text = str(e.value)
        assert "no subscription accepted this message: 'sns:orders' (sent in: something happens): m1" in text
        assert '"kind": "refund"' in text  # the attributes
        assert 'filter policy of sqs:pack (MessageAttributes): {"kind": ["order"]}' in text
        assert "story.dropped('sns:orders')" in text
        assert "no message from" not in text  # one cause, said once


def test_a_policy_on_the_body_and_a_message_one_queue_takes():
    with Routes() as f:
        f.topic()
        for name, kind in (("pack", "order"), ("refund", "refund")):
            f.queue(name)
            f.subscribe("sqs", name, FilterPolicyScope="MessageBody", FilterPolicy=json.dumps({"kind": [kind]}))
            f.on(name, name)
        f.publish('{"kind": "refund"}')
        assert [name for name, _ in f.seen] == ["refund"]
        with pytest.raises(MockError, match="(?s)no message from 'sqs:pack' reached.*'sqs:pack' did not get.*order"):
            f.story.check_flow()
        assert f.story.dropped("sns:orders") == []  # one subscription took it
        assert f.story.dropped("pack") == ['{"kind": "refund"}']
        f.story.check_flow()


def test_a_message_that_is_meant_to_be_dropped():
    with Routes() as f:
        f.topic()
        f.queue("pack")
        f.subscribe("sqs", "pack", FilterPolicy='{"kind": ["order"]}')
        f.on("pack")
        f.publish("m1", kind="refund")
        assert f.story.dropped("sns:orders") == ["m1"]
        f.story.check_flow()
        f.publish("m2", kind="refund")  # a later one is another matter
        with pytest.raises(MockError, match="no subscription accepted this message.*m2"):
            f.story.check_flow()


def test_without_moto_routing_is_not_evaluated_and_the_error_says_what_is_missing():
    """Probe N05 as it was written: stubs only, so nothing says that the queue is subscribed."""
    stub = {"service": "sns", "operation": "Publish", "response": {"MessageId": "sns-1"}}
    with Routes(moto=(), stubs=[stub]) as f:
        f.on("pack")
        f.publish("m")
        with pytest.raises(MockError, match="(?s)no message from 'sqs:pack' reached.*'sns:orders'.*let moto hold both"):
            f.story.check_flow()


def test_a_stub_in_front_of_moto_still_sends_what_the_request_says():
    stub = {"service": "sns", "operation": "Publish", "response": {"MessageId": "stub-1"}}
    with Routes(stubs=[stub]) as f:
        f.topic()
        f.on("sns:orders")
        f.publish("m")
        assert f.events[0]["Records"][0]["Sns"]["MessageId"] == "stub-1"


def test_messages_sent_from_several_threads_are_each_delivered_once():
    from concurrent.futures import ThreadPoolExecutor

    with Routes() as f:
        url = f.queue("pack")
        f.on("pack")
        sqs = f.client("sqs")

        def act():
            with ThreadPoolExecutor(4) as pool:
                return list(pool.map(lambda n: sqs.send_message(QueueUrl=url, MessageBody=str(n)), range(24)))

        assert len(f.when(act).value) == 24
        assert sorted(f.bodies, key=int) == [str(n) for n in range(24)]
