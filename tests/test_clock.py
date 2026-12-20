"""Roadmap 4.1 (design H): one clock. `kit.clock` starts at the Unix epoch (so event fields are what they always were)
and moves only when the test says so; event times, S3 sequencers and SQS delays read it."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest

from mockkit import Kit, MockError
from mockkit.story import Story

R = "us-east-1"
Q = f"https://sqs.{R}.amazonaws.com/123456789012/pack"


def sqs_stub():
    return {"service": "sqs", "operation": "SendMessage", "times": 5, "response": {"MessageId": "m-1"}}


def test_the_clock_starts_at_the_epoch_and_moves_only_when_told():
    kit = Kit(settle=0)
    assert kit.clock.now() == datetime(1970, 1, 1, tzinfo=timezone.utc)
    kit.clock.advance(seconds=90)
    kit.clock.advance(minutes=1, hours=1)
    assert kit.clock.now() == datetime(1970, 1, 1, 1, 2, 30, tzinfo=timezone.utc)
    kit.clock.set(datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc))
    assert kit.clock.now().isoformat() == "2026-12-20T12:00:00+00:00"
    with pytest.raises(MockError, match="backwards"):
        kit.clock.advance(seconds=-1)
    with pytest.raises(MockError, match="timezone"):
        kit.clock.set(datetime(2026, 1, 1))


def test_event_times_follow_the_clock():
    kit = Kit(settle=0)
    kit.load_doc(
        {
            "aws": [
                sqs_stub(),
                {"service": "sns", "operation": "Publish", "response": {"MessageId": "s-1"}},
                {
                    "service": "events",
                    "operation": "PutEvents",
                    "response": {"FailedEntryCount": 0, "Entries": [{"EventId": "e-1"}]},
                },
            ]
        }
    )
    seen = []
    kit.aws.listeners.append(seen.append)
    with kit:
        kit.clock.set(datetime(2026, 12, 20, 12, 0, 5, 250000, tzinfo=timezone.utc))
        boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="x")
        boto3.client("sns", region_name=R).publish(TopicArn=f"arn:aws:sns:{R}:123456789012:t", Message="m")
        boto3.client("events", region_name=R).put_events(Entries=[{"Source": "s", "DetailType": "d", "Detail": "{}"}])
    sqs, sns, bus = (m.event for m in seen)
    assert sqs["Records"][0]["attributes"]["SentTimestamp"] == "1797768005250"
    assert sns["Records"][0]["Sns"]["Timestamp"] == "2026-12-20T12:00:05.250Z"
    assert bus["time"] == "2026-12-20T12:00:05Z"


def test_two_s3_events_for_one_key_have_rising_sequencers():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [{"service": "s3", "operation": "PutObject", "times": 2, "response": {"ETag": '"abc"'}}]})
    seen = []
    kit.aws.listeners.append(seen.append)
    with kit:
        s3 = boto3.client("s3", region_name=R)
        s3.put_object(Bucket="b", Key="k", Body=b"1")
        kit.clock.advance(seconds=1)
        s3.put_object(Bucket="b", Key="k", Body=b"2")
    first, second = (m.event["Records"][0]["s3"]["object"]["sequencer"] for m in seen)
    assert len(first) == len(second) and int(second, 16) > int(first, 16)
    assert seen[1].event["Records"][0]["eventTime"] == "1970-01-01T00:00:01.000Z"


def test_a_delayed_message_waits_for_the_clock():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [sqs_stub()]})
    ran = []
    with kit:
        story = Story(kit, Path("."), Path("."))
        story.on("pack", "the warehouse packs", lambda event, context: ran.append(event["Records"][0]["body"]))
        boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="late", DelaySeconds=900)
        story._after_when()
        assert ran == []  # not yet visible
        kit.clock.advance(seconds=899)
        assert ran == []
        kit.clock.advance(seconds=1)
        assert ran == ["late"]
        story.check_results()


def test_a_message_without_delay_is_delivered_as_before():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [sqs_stub()]})
    ran = []
    with kit:
        story = Story(kit, Path("."), Path("."))
        story.on("pack", "the warehouse packs", lambda event, context: ran.append(1))
        boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="now")
        story._after_when()
    assert ran == [1]


def test_first_receive_time_is_the_delivery_time():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [sqs_stub()]})
    got = []
    with kit:
        story = Story(kit, Path("."), Path("."))
        story.on("pack", "packs", lambda event, context: got.append(event["Records"][0]["attributes"]))
        boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="x", DelaySeconds=60)
        kit.clock.advance(seconds=61)
        story._after_when()
    assert got[0]["SentTimestamp"] == "0" and got[0]["ApproximateFirstReceiveTimestamp"] == "61000"
    assert timedelta(seconds=61).total_seconds() == 61
