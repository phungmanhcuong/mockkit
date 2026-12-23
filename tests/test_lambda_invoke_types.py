"""Design K, the rest: a dry run does not run the function, a stub for an Event or DryRun call holds no payload, and
the payload of a failed function has the stack trace AWS sends (`fidelity/recorded/aws/pricing_error.json`)."""

import json
from pathlib import Path

import boto3
import pytest

from mockkit import AwsMock, Kit, MockError

ROOT = Path(__file__).resolve().parents[1]


def invoke(handler, **params):
    kit = Kit(settle=0)
    kit.answer("lambda.Invoke", lambda request: {"Payload": handler(request)})
    with kit:
        return boto3.client("lambda", region_name="us-east-1").invoke(FunctionName="f", **params)


def test_a_dry_run_does_not_run_the_local_handler():
    ran = []
    r = invoke(ran.append, InvocationType="DryRun")
    assert ran == [] and r["StatusCode"] == 204 and r["Payload"].read() == b""


def test_an_event_call_runs_it_and_hides_its_failure():
    ran = []

    def handler(request):
        ran.append(1)
        raise ValueError("late")

    r = invoke(handler, InvocationType="Event")
    assert ran == [1] and r["StatusCode"] == 202 and "FunctionError" not in r


@pytest.mark.parametrize("kind", ["Event", "DryRun"])
@pytest.mark.parametrize("payload", [{"total": 1}, {}, "text", {"$b64": "aGk="}])
def test_a_payload_in_a_stub_for_a_call_without_an_answer_fails_at_load(kind, payload):
    stub = {
        "service": "lambda",
        "operation": "Invoke",
        "match": {"InvocationType": kind},
        "response": {"Payload": payload},
    }
    with pytest.raises(MockError, match=f"InvocationType {kind} answers with an empty payload.*remove `Payload`"):
        AwsMock([stub])


@pytest.mark.parametrize("response", [{"StatusCode": 202}, {"Payload": ""}, {"Payload": {"$b64": ""}}])
def test_an_empty_payload_loads(response):
    match = {"InvocationType": "Event"}
    AwsMock([{"service": "lambda", "operation": "Invoke", "match": match, "response": response}])


def test_a_failed_function_answers_with_a_stack_trace_like_the_one_recorded_on_aws():
    def handler(request):
        raise KeyError("tax table missing")

    got = json.loads(invoke(handler)["Payload"].read())
    recorded = json.loads((ROOT / "fidelity/recorded/aws/pricing_error.json").read_text())
    want = recorded["aws"][0]["response"]["Payload"]
    assert {k: got[k] for k in ("errorMessage", "errorType")} == {k: want[k] for k in ("errorMessage", "errorType")}
    assert list(got) == list(want)
    last, line = got["stackTrace"][-1], want["stackTrace"][-1]
    assert last.endswith(', in handler\n    raise KeyError("tax table missing")\n') and line.endswith(last[-50:])
    assert last.startswith('  File "') and "aws.py" not in "".join(got["stackTrace"])  # not mockkit's own frame
