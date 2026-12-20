"""Roadmap 1.3 (design K): Lambda `Invoke` as AWS answers it. Expected values were read from real AWS on
20 Dec 2026 (../conformance-notes/1.3-lambda-invoke.txt): Event -> 202 with an empty payload, DryRun -> 204 with an
empty payload, a function that raises -> 200, FunctionError "Unhandled", the error JSON as payload."""

import io
import json

import boto3
import pytest

from mockkit import Kit, MockError

R = "us-east-1"


def lam():
    return boto3.client("lambda", region_name=R)


def stub(**kw):
    return {"service": "lambda", "operation": "Invoke", "response": {"StatusCode": 200, "Payload": {"total": 1}}, **kw}


def test_event_invocation_answers_202_with_no_payload_whatever_the_stub_says():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [stub()]})
    with kit:
        r = lam().invoke(FunctionName="f", InvocationType="Event", Payload=b"{}")
    assert r["StatusCode"] == 202 and r["Payload"].read() == b""


def test_dry_run_answers_204_with_no_payload():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [stub()]})
    with kit:
        r = lam().invoke(FunctionName="f", InvocationType="DryRun", Payload=b"{}")
    assert r["StatusCode"] == 204 and r["Payload"].read() == b""


def test_a_request_response_call_keeps_the_stub_answer():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [stub()]})
    with kit:
        r = lam().invoke(FunctionName="f", Payload=b"{}")
    assert r["StatusCode"] == 200 and json.loads(r["Payload"].read()) == {"total": 1}


def test_a_local_handler_that_raises_gives_a_function_error_not_an_exception():
    def handler(event):
        raise KeyError("total_cents")

    kit = Kit(settle=0)
    kit.answer("lambda.Invoke", lambda req: {"StatusCode": 200, "Payload": handler(req["Payload"])})
    with kit:
        r = lam().invoke(FunctionName="f", Payload=b"{}")
    body = json.loads(r["Payload"].read())
    assert r["StatusCode"] == 200 and r["FunctionError"] == "Unhandled"
    assert body["errorType"] == "KeyError" and "total_cents" in body["errorMessage"]


def test_an_answer_for_another_operation_that_raises_is_still_a_test_error():
    kit = Kit(settle=0)

    def bad(req):
        raise KeyError("x")

    kit.answer("sqs.SendMessage", bad)
    with pytest.raises(MockError, match="raised KeyError"), kit:
        boto3.client("sqs", region_name=R).send_message(
            QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/q", MessageBody="x"
        )


@pytest.mark.parametrize(
    "payload",
    [b'{"country": "SG", "n": 1}', '{"n": 1, "country": "SG"}', io.BytesIO(b'{"n":1,"country":"SG"}')],
    ids=["bytes", "str-other-order", "file-no-spaces"],
)
def test_a_payload_is_matched_after_parsing(payload):
    kit = Kit(settle=0)
    kit.load_doc({"aws": [stub(match={"Payload": {"country": "SG"}})]})
    with kit:
        assert lam().invoke(FunctionName="f", Payload=payload)["StatusCode"] == 200
