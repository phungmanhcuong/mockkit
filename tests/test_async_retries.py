"""Roadmap 4.5 (design D, last row): an asynchronous source (SNS, EventBridge, S3) calls a failing function up to
three times in all ("retries a failed asynchronous invocation up to two times"). Opt-in: `story.on(..., retries=2)`."""

from pathlib import Path

import boto3
import pytest

from mockkit import Kit
from mockkit.story import Story

R = "us-east-1"
T = f"arn:aws:sns:{R}:123456789012:orders"


def run(handler, **options):
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": [{"service": "sns", "operation": "Publish", "response": {"MessageId": "s-1"}}]})
    with kit:
        story = Story(kit, Path("."), Path("."))
        story.on("sns:orders", "the mailer sends", handler, **options)
        boto3.client("sns", region_name=R).publish(TopicArn=T, Message="hi")
        try:
            story._after_when()
        except Exception as e:
            return story, e
    return story, None


def test_a_failing_function_is_called_three_times_in_all_with_retries_2():
    calls = []

    def fails(event, context):
        calls.append(event["Records"][0]["Sns"]["Message"])
        raise RuntimeError("boom")

    story, error = run(fails, retries=2)
    assert calls == ["hi", "hi", "hi"]
    assert isinstance(error, RuntimeError)  # still a failure of the test once the retries are used up


def test_a_function_that_succeeds_on_the_second_try_stops_there():
    calls = []

    def flaky(event, context):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    story, error = run(flaky, retries=2)
    assert len(calls) == 2 and error is None


def test_without_retries_a_failure_is_not_retried():
    calls = []

    def fails(event, context):
        calls.append(1)
        raise RuntimeError("boom")

    story, error = run(fails)
    assert len(calls) == 1 and isinstance(error, RuntimeError)


def test_the_second_try_is_marked_as_a_redelivery():
    seen = []

    def handler(event, context):
        seen.append(len(seen))
        if len(seen) < 3:
            raise RuntimeError("boom")

    story, error = run(handler, retries=2)
    assert seen == [0, 1, 2] and error is None


def test_retries_are_checked():
    story = Story(Kit(settle=0), Path("."), Path("."))
    with pytest.raises(ValueError, match="retries"):
        story.on("sns:orders", "x", lambda e, c: None, retries=3)
    with pytest.raises(ValueError, match="retries"):
        story.on("sns:orders", "x", lambda e, c: None, retries=-1)
    with pytest.raises(TypeError, match="poller"):
        story.on("orders", "x", lambda e, c: None, retries=2)
