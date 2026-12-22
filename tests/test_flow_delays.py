"""Design H in flows: "SQS delay and visibility in flows" read the clock, and a message the clock never reached is said.

Rules: DelaySeconds, "If you don't specify a value, the default value for the queue applies"; "When you set FifoQueue,
you can't set DelaySeconds per message"
(https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html)."""

import pytest
from botocore.exceptions import ClientError
from flow_helper import Flow, attributes

from mockkit import MockError


def fails_once(event, context):
    if event["Records"][0]["attributes"]["ApproximateReceiveCount"] == "1":
        raise RuntimeError("boom")


@pytest.mark.parametrize("options", [{}, {"batch_size": 10}], ids=["plain", "poller"])
def test_a_delayed_message_the_clock_never_reached_fails_the_flow_and_is_named(options):
    with Flow() as f:
        f.on(**options)
        f.send("now")
        f.send("late", DelaySeconds=900)
        with pytest.raises(MockError) as e:
            f.story.check_flow()
        text = str(e.value)
        assert "'sqs:orders' was never delivered (sent in: orders are placed): late" in text
        assert "1970-01-01T00:15:00.000Z" in text and "clock.advance(seconds=900)" in text
        f.clock.advance(seconds=900)
        f.story.check_flow()
    assert f.calls == [["now"], ["late"]]


def test_delayed_messages_come_in_the_order_of_their_time():
    with Flow(batch_size=1) as f:
        f.on()
        f.send("45", DelaySeconds=45)
        f.send("30", DelaySeconds=30)
        f.clock.advance(seconds=60)
    assert f.calls == [["30"], ["45"]]


@pytest.mark.parametrize("moto", [(), ("sqs",)], ids=["option", "moto-queue"])
def test_the_queues_own_delay_applies_and_the_message_can_override_it(moto):
    with Flow(moto=moto) as f:
        if moto:
            f.sqs.set_queue_attributes(QueueUrl=f.url, Attributes={"DelaySeconds": "60"})
            f.on()
        else:
            f.on(delay_seconds=60)
        f.send("default")
        f.send("zero", DelaySeconds=0)
        f.send("own", DelaySeconds=10)
        assert f.calls == [["zero"]]
        f.clock.advance(seconds=10)
        assert f.calls == [["zero"], ["own"]]
        f.clock.advance(seconds=49)
        assert f.calls == [["zero"], ["own"]]
        f.clock.advance(seconds=1)
        assert f.calls == [["zero"], ["own"], ["default"]]


def test_a_queue_delay_works_for_a_fifo_queue_and_a_message_delay_is_refused():
    with Flow("orders.fifo", delay_seconds=60) as f:
        f.on()
        f.send("a", MessageGroupId="g")
        assert f.calls == []
        f.clock.advance(seconds=60)
        assert f.calls == [["a"]]
        refused = f.send("b", MessageGroupId="g", DelaySeconds=5)
        assert refused.raised(ClientError, "Value 5 for parameter DelaySeconds is invalid")  # AWS's answer
        assert f.calls == [["a"]]
        f.kit.aws.limits = False
        with pytest.raises(MockError, match="DelaySeconds=5.*FIFO queue"):  # the flow still says it
            f.send("c", MessageGroupId="g", DelaySeconds=5)


def test_a_returned_message_is_visible_again_when_the_clock_passes_the_visibility_timeout():
    with Flow(visibility_timeout=30, timeout=10) as f:
        f.on(fails_once)
        f.send("a")
        assert f.calls == [["a"]]
        with pytest.raises(MockError, match=r"never delivered .*a\n?.*clock.advance\(seconds=30\)"):
            f.story.check_flow()
        f.clock.advance(seconds=29)
        assert f.calls == [["a"]]
        f.clock.advance(seconds=1)
        assert f.calls == [["a"], ["a"]]
        f.story.check_flow()


def test_the_visibility_timeout_counts_from_the_receive_not_from_the_failure():
    def handler(event, context):
        f.clock.advance(seconds=8)
        fails_once(event, context)

    with Flow(visibility_timeout=30, timeout=10) as f:
        f.on(handler)
        f.send("a")
        f.clock.advance(seconds=21)
        assert len(f.calls) == 1
        f.clock.advance(seconds=1)
        assert len(f.calls) == 2


def test_without_a_visibility_timeout_a_returned_message_comes_back_at_once():
    with Flow(batch_size=1) as f:
        f.on(fails_once)
        f.send("a")
    assert f.calls == [["a"], ["a"]]


@pytest.mark.parametrize("moto", [(), ("sqs",)], ids=["stubs", "moto"])
def test_a_handler_that_changes_the_visibility_sets_its_own_backoff(moto):
    def handler(event, context):
        r = event["Records"][0]
        f.sqs.change_message_visibility(QueueUrl=f.url, ReceiptHandle=r["receiptHandle"], VisibilityTimeout=120)
        fails_once(event, context)

    with Flow(moto=moto, batch_size=1) as f:
        if not moto:
            f.kit.load_doc({"aws": [{"service": "sqs", "operation": "ChangeMessageVisibility", "response": {}}]})
        f.on(handler)
        f.send("a")
        f.clock.advance(seconds=119)
        assert len(f.calls) == 1
        f.clock.advance(seconds=1)
        assert len(f.calls) == 2


def test_the_first_receive_time_stays_on_a_redelivery():
    def handler(event, context):
        f.clock.advance(seconds=2)
        fails_once(event, context)

    with Flow(batch_size=1) as f:
        f.on(handler)
        f.clock.advance(seconds=100)
        f.send("a")
    assert [attributes(e, "ApproximateFirstReceiveTimestamp") for e in f.events] == [["100000"], ["100000"]]


def test_moving_the_clock_inside_a_handler_delivers_after_the_handler():
    order = []

    def handler(event, context):
        body = event["Records"][0]["body"]
        order.append(f"{body} starts")
        if body == "slow":
            f.clock.advance(seconds=2)
        order.append(f"{body} ends")

    with Flow(batch_size=1) as f:
        f.on(handler)

        def place():
            f._send(["late"], {"DelaySeconds": 1})
            f._send(["slow"], {})

        f.story.when("orders are placed", place)
    assert order == ["slow starts", "slow ends", "late starts", "late ends"]


@pytest.mark.parametrize(
    "options, text",
    [
        ({"visibility_timeout": 43201}, "visibility_timeout must be 0 to 43200"),
        ({"visibility_timeout": 10, "timeout": 30}, "timeout of 30 seconds is over the queue's visibility timeout"),
        ({"delay_seconds": 901}, "delay_seconds must be 0 to 900"),
        ({"timeout": 1801}, "at most 1800"),
    ],
)
def test_queue_and_function_settings_are_checked(options, text):
    with Flow() as f, pytest.raises(ValueError, match=text):
        f.on(**options)
