"""Roadmap 4.2 (design D): the poller between an SQS queue and a Lambda function. One test per behaviour of the
design's table. The rules come from the AWS Lambda documentation for SQS event source mappings (doc 11 of the
review): batches, the whole batch returns when the function fails, partial batch responses, the redrive policy, the
context object, the timeout and the environment variables."""

import os
from pathlib import Path

import boto3
import pytest

from mockkit import Kit, MockError
from mockkit.story import Story

R = "us-east-1"
Q = f"https://sqs.{R}.amazonaws.com/123456789012/orders"


class Flow:
    """A kit whose SendMessage answers with a fresh MessageId each time, and a story with one consumer."""

    def __init__(self, **options):
        self.kit = Kit(settle=0, strict=False)
        self.n = 0

        def answer(request):
            self.n += 1
            return {"MessageId": f"m-{self.n}"}

        self.kit.answer("sqs.SendMessage", answer, times=50, lenient=True)
        self.options = options
        self.calls = []

    def __enter__(self):
        self.kit.__enter__()
        self.story = Story(self.kit, Path("."), Path("."))
        return self

    def __exit__(self, *exc):
        self.kit.__exit__(*exc)

    def consumer(self, handler, **options):
        def wrapped(event, context):
            self.calls.append([r["body"] for r in event["Records"]])
            return handler(event, context)

        self.story.on("orders", "the worker handles orders", wrapped, **{**self.options, **options})

    def send(self, *bodies):
        sqs = boto3.client("sqs", region_name=R)
        for body in bodies:
            sqs.send_message(QueueUrl=Q, MessageBody=body)
        self.story._after_when()


def ok(event, context):
    return None


def test_a_poller_collects_up_to_batch_size_messages_into_one_event():
    with Flow(batch_size=3) as f:
        f.consumer(ok)
        f.send("a", "b", "c", "d", "e")
    assert f.calls == [["a", "b", "c"], ["d", "e"]]


def test_a_consumer_without_poller_options_still_gets_one_record_per_call():
    with Flow() as f:
        f.consumer(ok)
        f.send("a", "b")
    assert f.calls == [["a"], ["b"]]


def test_a_batch_the_function_handled_is_deleted_and_not_delivered_again():
    with Flow(batch_size=10) as f:
        f.consumer(ok)
        f.send("a", "b")
        f.story._after_when()
    assert f.calls == [["a", "b"]]


def test_when_the_function_raises_the_whole_batch_comes_back_with_a_higher_receive_count():
    seen = []

    def flaky(event, context):
        seen.append([r["attributes"]["ApproximateReceiveCount"] for r in event["Records"]])
        if len(seen) == 1:
            raise RuntimeError("boom")

    with Flow(batch_size=10) as f:
        f.consumer(flaky)
        f.send("a", "b")
    assert f.calls == [["a", "b"], ["a", "b"]]
    assert seen == [["1", "1"], ["2", "2"]]


def test_batch_item_failures_return_only_the_listed_messages():
    def handler(event, context):
        first = event["Records"][0]["messageId"]
        if event["Records"][0]["attributes"]["ApproximateReceiveCount"] == "1":
            return {"batchItemFailures": [{"itemIdentifier": event["Records"][1]["messageId"]}]}
        assert first  # the retry carries only the failed one

    with Flow(batch_size=10, report_batch_item_failures=True) as f:
        f.consumer(handler)
        f.send("a", "b", "c")
    assert f.calls == [["a", "b", "c"], ["b"]]


@pytest.mark.parametrize(
    "bad",
    [
        {"batchItemFailures": [{"itemIdentifier": "no-such-message"}]},
        {"batchItemFailures": [{"itemIdentifier": ""}]},
        {"batchItemFailures": [{"itemIdentifier": None}]},
        {"batchItemFailures": "oops"},
        {"batchItemFailures": [{"wrong": "m-1"}]},
        ["m-1"],
    ],
    ids=["unknown-id", "empty-id", "null-id", "not-a-list", "wrong-key", "not-an-object"],
)
def test_an_invalid_partial_batch_response_fails_the_whole_batch(bad):
    answers = [bad, None]

    def handler(event, context):
        return answers.pop(0)

    with Flow(batch_size=10, report_batch_item_failures=True) as f:
        f.consumer(handler)
        f.send("a", "b")
    assert f.calls == [["a", "b"], ["a", "b"]]


def test_a_response_without_batch_item_failures_means_all_succeeded():
    with Flow(batch_size=10, report_batch_item_failures=True) as f:
        f.consumer(lambda event, context: {"statusCode": 200})
        f.send("a", "b")
    assert f.calls == [["a", "b"]]


def test_a_message_received_max_receive_count_times_moves_to_the_dead_letter_queue():
    def always_fails(event, context):
        raise ValueError("poison")

    with Flow(batch_size=1, max_receive_count=3, dead_letter="orders-dlq") as f:
        f.consumer(always_fails)
        dlq = []
        f.story.on(
            "orders-dlq",
            "someone looks at the dead letters",
            lambda event, context: dlq.append(event["Records"][0]["body"]),
        )
        f.send("poison", "fine-later")
    assert f.calls == [["poison"], ["fine-later"]] * 3  # a failed message comes back behind the others
    assert f.story.dead_letters("orders-dlq") == ["poison", "fine-later"]
    assert dlq == ["poison", "fine-later"]


def test_a_message_that_keeps_failing_with_no_dead_letter_queue_fails_the_test_with_its_history():
    def always_fails(event, context):
        raise ValueError("poison")

    with pytest.raises(MockError) as e:
        with Flow(batch_size=1) as f:
            f.consumer(always_fails)
            f.send("poison")
    text = str(e.value)
    assert "no dead-letter queue" in text and "receive 1: ValueError: poison" in text and "receive 10" in text


def test_the_context_has_what_the_python_runtime_gives():
    got = {}

    def handler(event, context):
        got.update(
            id=context.aws_request_id,
            name=context.function_name,
            arn=context.invoked_function_arn,
            memory=context.memory_limit_in_mb,
            left=context.get_remaining_time_in_millis(),
            version=context.function_version,
            group=context.log_group_name,
        )

    with Flow(batch_size=1, timeout=30, function_name="order-worker") as f:
        f.consumer(handler)
        f.send("a")
    assert got["name"] == "order-worker" and got["arn"] == f"arn:aws:lambda:{R}:123456789012:function:order-worker"
    assert got["memory"] == "128" and got["left"] == 30000 and got["version"] == "$LATEST"
    assert got["group"] == "/aws/lambda/order-worker" and len(got["id"]) == 36


def test_remaining_time_follows_the_fake_clock_and_a_handler_over_its_timeout_fails():
    left = []
    first = [True]

    def slow(event, context):
        if first[0]:
            first[0] = False
            f.kit.clock.advance(seconds=10)
            left.append(context.get_remaining_time_in_millis())
        else:
            left.append(context.get_remaining_time_in_millis())

    with Flow(batch_size=1, timeout=5) as f:
        f.consumer(slow)
        f.send("a")
    assert left == [0, 5000]  # the first run went 10 s over a 5 s timeout: it counts as failed, the retry is on time
    assert len(f.calls) == 2


def test_the_function_name_and_region_are_in_the_environment_while_the_handler_runs():
    seen = {}

    def handler(event, context):
        seen.update(name=os.environ.get("AWS_LAMBDA_FUNCTION_NAME"), region=os.environ.get("AWS_REGION"))

    before = os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    with Flow(batch_size=1, function_name="order-worker") as f:
        f.consumer(handler)
        f.send("a")
    assert seen == {"name": "order-worker", "region": R}
    assert os.environ.get("AWS_LAMBDA_FUNCTION_NAME") == before


def test_poller_options_are_checked():
    kit = Kit(settle=0)
    story = Story(kit, Path("."), Path("."))
    with pytest.raises(TypeError, match="SQS"):
        story.on("sns:orders", "x", ok, batch_size=5)
    with pytest.raises(ValueError, match="batch_size"):
        story.on("orders", "x", ok, batch_size=0)
    with pytest.raises(ValueError, match="max_receive_count"):
        story.on("orders", "x", ok, max_receive_count=0)
    with pytest.raises(ValueError, match="timeout"):
        story.on("orders", "x", ok, timeout=0)
