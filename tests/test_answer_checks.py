"""Design B, the checks of an answer when a mock file loads: enum values that only look like a placeholder, enum map
keys, required members when asked for, and bytes inside an event-stream chunk."""

import json

import boto3
import pytest

from mockkit import AwsMock, Kit, MockError

R = "us-east-1"


def S(service, operation, response, **kw):
    return {"service": service, "operation": operation, "response": response, **kw}


# -- enum values and placeholders ------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["bogus{x}", "{", "{mysql_hosts}", "SUCCEEDED{mysql_host}"])
def test_a_brace_does_not_switch_the_enum_check_off(value):
    with pytest.raises(MockError, match="is not one of"):
        AwsMock([S("textract", "GetDocumentAnalysis", {"JobStatus": value})])


def test_mockkits_own_placeholders_still_load():
    endpoint = {"Address": "{mysql_host}", "Port": "{mysql_port}"}
    AwsMock([S("rds", "DescribeDBInstances", {"DBInstances": [{"Endpoint": endpoint}]})])
    AwsMock(
        [
            S("textract", "StartDocumentAnalysis", {"JobId": "j"}, remember={"tag": "JobTag"}),
            S("textract", "GetDocumentAnalysis", {"JobStatus": "${tag}"}),
        ]
    )


def test_a_map_key_must_be_a_value_the_model_lists():
    actions = {"NOT_A_POINT": [{"Name": "a"}]}
    with pytest.raises(MockError) as e:
        AwsMock([S("appconfig", "CreateExtension", {"Actions": actions})])
    assert "'NOT_A_POINT' is not one of" in str(e.value) and "PRE_START_DEPLOYMENT" in str(e.value)
    AwsMock([S("appconfig", "CreateExtension", {"Actions": actions}, open_enums=True)])
    AwsMock([S("appconfig", "CreateExtension", {"Actions": {"PRE_START_DEPLOYMENT": [{"Name": "a"}]}})])


# -- required members, when asked for --------------------------------------------------------------------------------

USAGE = {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}
CONVERSE = {
    "output": {"message": {"role": "assistant", "content": [{"text": "hi"}]}},
    "stopReason": "end_turn",
    "usage": USAGE,
    "metrics": {"latencyMs": 3},
}
SHORT = {**CONVERSE, "usage": {"inputTokens": 1}, "output": {"message": {"content": []}}}


def test_a_short_answer_loads_without_the_switch():
    AwsMock([S("bedrock-runtime", "Converse", SHORT)])


def test_complete_names_every_missing_required_member_at_load():
    with pytest.raises(MockError) as e:
        AwsMock([S("bedrock-runtime", "Converse", SHORT, complete=True)])
    text = str(e.value)
    for path in ("response.usage.outputTokens", "response.usage.totalTokens", "response.output.message.role"):
        assert path in text
    assert "stopReason" not in text and '"partial": true' in text
    AwsMock([S("bedrock-runtime", "Converse", CONVERSE, complete=True)])


def test_complete_looks_inside_lists_maps_and_event_streams():
    with pytest.raises(MockError, match=r"response.stream\[1\].messageStart.role"):
        AwsMock(
            [
                S(
                    "bedrock-runtime",
                    "ConverseStream",
                    {"stream": [{"messageStart": {"role": "assistant"}}, {"messageStart": {}}]},
                    complete=True,
                )
            ]
        )


def test_the_switch_for_every_stub_and_partial_for_one():
    with pytest.raises(MockError, match="response.usage.outputTokens"):
        Kit(complete_answers=True).load_doc({"aws": [S("bedrock-runtime", "Converse", SHORT)]})
    Kit(complete_answers=True).load_doc({"aws": [S("bedrock-runtime", "Converse", SHORT, partial=True)]})


def test_the_answer_of_a_function_is_checked_when_it_answers():
    kit = Kit(settle=0, complete_answers=True)
    kit.answer("bedrock-runtime.Converse", lambda request: SHORT)
    with kit, pytest.raises(MockError, match="response.usage.outputTokens"):
        boto3.client("bedrock-runtime", region_name=R).converse(modelId="m", messages=[])


@pytest.mark.parametrize(
    "keys,message",
    [
        ({"complete": "yes"}, "`complete` must be true or false"),
        ({"partial": 1}, "`partial` must be true or false"),
        ({"complete": True, "partial": True}, "`complete` and `partial`"),
    ],
)
def test_complete_and_partial_are_checked(keys, message):
    with pytest.raises(MockError, match=message):
        AwsMock([S("bedrock-runtime", "Converse", {}, **keys)])


def test_the_ini_switch_reaches_the_fixture_and_json_cases(pytester, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", R)
    stub = S("bedrock-runtime", "Converse", SHORT)
    pytester.makeini("[pytest]\nmockkit_complete_answers = true\n")
    pytester.makefile(".json", stubs=json.dumps({"aws": [stub]}))
    case = {"name": "n", "input": ["ab"], "output": 2, "mocks": "stubs.json"}
    (pytester.path / "one.cases.json").write_text(json.dumps({"call": "builtins:len", "cases": [case]}))
    pytester.makepyfile('import pytest\n@pytest.mark.mockkit("stubs.json")\ndef test_a(mockkit): pass\n')
    result = pytester.runpytest("-p", "no:cacheprovider")
    result.assert_outcomes(errors=1, failed=1)
    result.stdout.fnmatch_lines(["*response.usage.outputTokens*"])


# -- bytes in a chunk of an event stream -----------------------------------------------------------------------------


def chunks(body):
    stub = S("bedrock-runtime", "InvokeModelWithResponseStream", {"body": [{"chunk": {"bytes": body}}]})
    with AwsMock([stub]):
        r = boto3.client("bedrock-runtime", region_name=R).invoke_model_with_response_stream(modelId="m", body=b"{}")
        return [e["chunk"]["bytes"] for e in r["body"]]


def test_b64_in_a_chunk_is_decoded():
    assert chunks({"$b64": "/wCA"}) == [b"\xff\x00\x80"]
    assert chunks({"type": "delta"}) == [b'{"type": "delta"}']  # JSON written inline stays JSON


@pytest.mark.parametrize("bad", ["not base64!", 5, None])
def test_b64_that_is_not_base64_fails_at_load(bad):
    with pytest.raises(MockError, match="not base64"):
        chunks({"$b64": bad})
    with pytest.raises(MockError, match="not base64"):
        AwsMock([S("s3", "GetObject", {"Body": {"$b64": bad}})])
