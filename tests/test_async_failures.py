"""Design D, last row: a failing asynchronous invocation is tried again, on the clock when asked, and what fails every
try goes to the function's dead-letter queue or on-failure destination.

Rules: "by default Lambda attempts to run it two more times, with a one-minute wait between the first two attempts, and
two minutes between the second and third attempts"
(https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html); the record and the dead-letter
attributes: https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-retain-records.html."""

import json

import boto3
import pytest
from flow_helper import Flow, R

from mockkit import MockError

TOPIC = f"arn:aws:sns:{R}:123456789012:notes"


def publish(f):
    sns = boto3.client("sns", region_name=R)
    return f.story.when("a note is sent", sns.publish, TopicArn=TOPIC, Message="hi")


def failing(times):
    def handler(event, context):
        handler.ids.append(context.aws_request_id if context else None)
        if len(handler.ids) <= times:
            raise ValueError("no mail server")

    handler.ids = []
    return handler


def test_the_waits_between_tries_pass_on_the_clock_when_asked():
    handler = failing(2)
    with Flow() as f:
        f.on(handler, source="sns:notes", retries=2, retry_waits=True, function_name="mailer")
        publish(f)
        tries = [len(handler.ids)]
        for seconds in (59, 1, 119, 1):
            f.clock.advance(seconds=seconds)
            tries.append(len(handler.ids))
        f.story.check_results()
        f.story.check_flow()
    assert tries == [1, 1, 2, 2, 3]
    assert len(set(handler.ids)) == 1  # one invocation, three tries: the request id stays


def test_a_try_the_clock_never_reached_fails_the_flow():
    with Flow() as f:
        f.on(failing(1), source="sns:notes", retries=2, retry_waits=True)
        publish(f)
        assert "ValueError: no mail server; tried again in 60 seconds" in f.story.transcript()
        with pytest.raises(MockError, match=r"'sns:notes' was never delivered(.|\n)*advance\(seconds=60\)"):
            f.story.check_flow()


def test_the_error_counts_after_the_last_try():
    with Flow() as f:
        f.on(failing(3), source="sns:notes", retries=2, retry_waits=True)
        publish(f)
        f.clock.advance(minutes=1)
        with pytest.raises(ValueError, match="no mail server"):
            f.clock.advance(minutes=2)


def test_a_dead_letter_queue_gets_the_event_as_it_is_with_the_error_in_attributes():
    dead = []
    with Flow() as f:
        f.on(failing(3), source="sns:notes", retries=2, dead_letter="failed-notes", function_name="mailer")
        f.story.on("failed-notes", "support looks at it", lambda event, context: dead.append(event["Records"][0]))
        publish(f)
        f.story.check_results()
        f.story.check_flow()
        assert f.story.dead_letters("failed-notes") == [dead[0]["body"]]
    assert json.loads(dead[0]["body"]) == f.events[0]
    attributes = dead[0]["messageAttributes"]
    assert {k: v["stringValue"] for k, v in attributes.items()} == {
        "RequestID": "00000000-0000-4000-8000-000000000001",
        "ErrorCode": "200",
        "ErrorMessage": "no mail server",
    }
    assert attributes["ErrorCode"]["dataType"] == "Number"


def test_an_on_failure_destination_gets_the_invocation_record():
    records = []
    with Flow() as f:
        f.on(failing(3), source="sns:notes", retries=2, on_failure="failures", function_name="mailer")
        f.story.on("failures", "support looks at it", lambda e, c: records.append(json.loads(e["Records"][0]["body"])))
        publish(f)
        f.story.check_flow()
    assert records == [
        {
            "version": "1.0",
            "timestamp": "1970-01-01T00:00:00.000Z",
            "requestContext": {
                "requestId": "00000000-0000-4000-8000-000000000001",
                "functionArn": f"arn:aws:lambda:{R}:123456789012:function:mailer:$LATEST",
                "condition": "RetriesExhausted",
                "approximateInvokeCount": 3,
            },
            "requestPayload": f.events[0],
            "responseContext": {"statusCode": 200, "executedVersion": "$LATEST", "functionError": "Unhandled"},
            "responsePayload": {"errorMessage": "no mail server", "errorType": "ValueError"},
        }
    ]


def test_the_destination_queue_in_moto_holds_the_message():
    with Flow("failures", moto=["sqs", "sns"]) as f:
        topic = f.kit.topic("notes", region=R)
        f.on(failing(1), source="sns:notes", dead_letter="failures")
        sns = boto3.client("sns", region_name=R)
        f.story.when("a note is sent", sns.publish, TopicArn=topic, Message="hi")
        (message,) = f.sqs.receive_message(QueueUrl=f.url, MessageAttributeNames=["All"])["Messages"]
        assert json.loads(message["Body"]) == f.events[0]
        assert message["MessageAttributes"]["ErrorMessage"]["StringValue"] == "no mail server"


def test_a_timeout_is_a_failed_try():
    with Flow() as f:
        slow = iter([10, 0])
        f.on(lambda e, c: f.clock.advance(seconds=next(slow)) and None, source="sns:notes", retries=2, timeout=5)
        publish(f)
        f.story.check_results()
    assert len(f.events) == 2


def test_a_function_started_with_invocation_type_event_is_a_step_of_the_flow():
    """Design D names `Invoke` with `Event` among the asynchronous sources."""
    with Flow() as f:
        f.kit.load_doc({"aws": [{"service": "lambda", "operation": "Invoke", "response": {}, "times": 4}]})
        f.on(failing(1), source="lambda:tax", retries=2)
        client = boto3.client("lambda", region_name=R)
        for name in ("tax", f"arn:aws:lambda:{R}:123456789012:function:tax:prod"):
            f.story.when(
                "tax is worked out", client.invoke, FunctionName=name, InvocationType="Event", Payload=b'{"n":1}'
            )
        f.story.when("a request waits for the answer", client.invoke, FunctionName="tax", Payload=b'{"n": 2}')
        other = {"FunctionName": "tax", "InvocationType": "Event", "Payload": b"not JSON"}
        f.story.when("a payload AWS refuses is sent", client.invoke, **other)
        f.story.check_results()
    assert f.events == [{"n": 1}] * 3  # the first try, its retry, and the second message


@pytest.mark.parametrize(
    "source, options, text",
    [
        ("orders", {"on_failure": "x"}, "on_failure"),
        ("orders", {"retry_waits": True}, "retries"),
        ("sns:notes", {"retry_waits": True}, "needs retries="),
        ("sns:notes", {"on_failure": "x.fifo"}, "standard queue"),
        ("sns:notes", {"dead_letter": "x.fifo"}, "standard queue"),
        ("sns:notes", {"max_receive_count": 3, "dead_letter": "x"}, "SQS queue"),
        ("sns:notes", {"mode": "poller"}, "SQS queue"),
    ],
)
def test_options_that_do_not_fit_the_source_are_refused(source, options, text):
    with Flow() as f, pytest.raises((TypeError, ValueError), match=text):
        f.on(source=source, **options)
