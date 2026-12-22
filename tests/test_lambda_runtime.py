"""Design D: the context object and the environment Lambda gives a Python function. The fields are those of
https://docs.aws.amazon.com/lambda/latest/dg/python-context.html, the variables those of "Defined runtime environment
variables" (https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html)."""

import os
import time

import pytest
from flow_helper import Flow, R

LAMBDA = [
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_LAMBDA_FUNCTION_NAME",
    "AWS_LAMBDA_FUNCTION_VERSION",
    "AWS_LAMBDA_FUNCTION_MEMORY_SIZE",
    "AWS_LAMBDA_INITIALIZATION_TYPE",
    "AWS_LAMBDA_LOG_GROUP_NAME",
    "AWS_LAMBDA_LOG_STREAM_NAME",
]


def look(source="orders", **options):
    seen = {}

    def handler(event, context):
        seen.update(context=context, env={k: os.environ.get(k) for k in LAMBDA})

    before = dict(os.environ)
    with Flow() as f:
        inside = {k: os.environ.get(k) for k in LAMBDA}
        f.on(handler, source=source, **options)
        if source == "orders":
            f.send("a")
        else:
            import boto3

            sns = boto3.client("sns", region_name=R)
            f.story.when("a note is sent", sns.publish, TopicArn=f"arn:aws:sns:{R}:123456789012:t", Message="hi")
        assert {k: os.environ.get(k) for k in LAMBDA} == inside  # the old values are back
    assert dict(os.environ) == before
    return seen


def test_the_context_has_every_documented_field():
    context = look(function_name="order-worker")["context"]
    assert context.function_name == "order-worker" and context.function_version == "$LATEST"
    assert context.invoked_function_arn.endswith(":function:order-worker") and context.aws_request_id
    assert context.memory_limit_in_mb == "128"  # text: the runtime reads it from the environment
    assert context.log_group_name == "/aws/lambda/order-worker" and context.log_stream_name
    assert context.client_context is None  # only a mobile app sends one
    assert context.identity.cognito_identity_id is None and context.identity.cognito_identity_pool_id is None


def test_the_environment_has_the_variables_lambda_defines():
    seen = look(function_name="order-worker")
    assert seen["env"] == {
        "AWS_REGION": R,
        "AWS_DEFAULT_REGION": R,
        "AWS_LAMBDA_FUNCTION_NAME": "order-worker",
        "AWS_LAMBDA_FUNCTION_VERSION": "$LATEST",
        "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": "128",
        "AWS_LAMBDA_INITIALIZATION_TYPE": "on-demand",
        "AWS_LAMBDA_LOG_GROUP_NAME": seen["context"].log_group_name,
        "AWS_LAMBDA_LOG_STREAM_NAME": seen["context"].log_stream_name,
    }


def test_an_asynchronous_consumer_gets_a_context_when_asked():
    assert look("sns:t")["context"] is None  # as before
    assert look("sns:t", function_name="mailer")["context"].function_name == "mailer"
    assert look("sns:t", timeout=20)["context"].get_remaining_time_in_millis() == 20000


def test_the_timeout_goes_up_to_the_maximum_of_lambda():
    """ "The default is 3 seconds, and the maximum allowed value is 1,800 seconds"
    (https://docs.aws.amazon.com/lambda/latest/api/API_CreateFunction.html)."""
    assert look(timeout=1800)["context"].get_remaining_time_in_millis() == 1800000
    assert look(batch_size=1)["context"].get_remaining_time_in_millis() == 3000
    with pytest.raises(ValueError, match="at most 1800 seconds"):
        look(timeout=1801)


def test_a_handler_that_really_sleeps_past_its_timeout_failed():
    with Flow(timeout=0.05) as f:
        f.on(lambda event, context: time.sleep(0.1) if len(f.calls) == 1 else None)
        f.send("a")
        assert "Task timed out after 0.05 seconds" in f.story.transcript()
    assert f.calls == [["a"], ["a"]]


def test_without_a_timeout_a_slow_machine_does_not_matter(monkeypatch):
    ticks = iter(range(0, 1000, 10))
    with Flow(batch_size=10) as f:
        f.on()
        monkeypatch.setattr("mockkit.story.time.monotonic", lambda: next(ticks))
        f.send("a")
        monkeypatch.undo()
    assert f.calls == [["a"]]
