"""Regressions for the round-2 review findings that reproduced (Gemini Neon High, 2 Dec 2026)."""

import json
import tempfile

import boto3
import pytest
import requests

from mockkit import AwsMock, HttpMock, Kit, MockError, openapi
from mockkit.aws import scrub, stream_to_json
from mockkit.llm import _drop_nulls, fake, strict_schema
from mockkit.spec import matches

LIST = {"service": "dynamodb", "operation": "ListTables"}


def ddb():
    return boto3.client("dynamodb", region_name="ap-southeast-1")


# -- AWS ------------------------------------------------------------------------------------------------------
def test_d02_file_objects_in_requests_do_not_break_matching():
    s3 = boto3.client("s3", region_name="ap-southeast-1")
    with AwsMock([{"service": "s3", "operation": "PutObject", "match": {"Key": "k"}, "response": {}}]) as m:
        with tempfile.TemporaryFile() as f:
            f.write(b"x")
            f.seek(0)
            s3.put_object(Bucket="bkt", Key="k", Body=f)
    assert m.calls[0]["params"]["Body"] == "eA=="  # read for matching (base64 of b"x"), then rewound


@pytest.mark.parametrize("data", [b"\x89PNG\x00\xff", b'"ok"', b"plain text", b'{"a": 1}'])
def test_d05_stream_bodies_round_trip_exactly(data):
    stub = {**{"service": "s3", "operation": "GetObject"}, "response": {"Body": stream_to_json(data)}}
    with AwsMock([stub]):
        got = boto3.client("s3", region_name="ap-southeast-1").get_object(Bucket="bkt", Key="k")["Body"].read()
    assert got == data or json.loads(got) == json.loads(data)


def test_d07_inner_mock_wins_even_for_a_client_used_before():
    c = ddb()
    outer = AwsMock([{**LIST, "response": {"TableNames": ["outer"]}}])
    inner = AwsMock([{**LIST, "response": {"TableNames": ["inner"]}}])
    with outer:
        assert c.list_tables()["TableNames"] == ["outer"]
        with inner:
            assert c.list_tables()["TableNames"] == ["inner"]
            assert ddb().describe_limits is not None
        assert c.list_tables()["TableNames"] == ["outer"]


def test_d07_outer_answers_what_inner_has_no_stub_for():
    with AwsMock([{**LIST, "response": {"TableNames": ["outer"]}}]), AwsMock([]):
        assert ddb().list_tables()["TableNames"] == ["outer"]


def test_d08_plain_null_attribute():
    stub = {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": {"pk": "a", "x": None}}}
    with AwsMock([stub]):
        assert ddb().get_item(TableName="tbl", Key={"pk": {"S": "a"}})["Item"]["x"] == {"NULL": True}


def test_d10_failed_recording_does_not_overwrite_and_one_file_only(write):
    f = write("rec.json", {"aws": [{**LIST, "response": {"TableNames": ["kept"]}}]})
    with pytest.raises(RuntimeError), Kit(f, record=True):
        raise RuntimeError("test failed half way")
    assert "kept" in f.read_text()
    with pytest.raises(MockError, match="one file"):
        Kit(f, write("b.json", {}), record=True).__enter__()


def test_d12_one_stub_list_reused_by_many_tests():
    stubs = [{**LIST, "times": 1, "response": {"TableNames": ["tbl"]}}]
    for _ in range(3):
        with AwsMock(stubs) as m:
            ddb().list_tables()
        assert m.unused() == []
    assert "_used" not in stubs[0]


def test_d13_bool_is_not_int_and_operators():
    assert not matches(True, 1) and not matches(0, False) and matches(True, True)
    assert matches(
        {"ConditionExpression": {"$regex": "attribute_not_exists"}}, {"ConditionExpression": "attribute_not_exists(pk)"}
    )
    assert matches({"ExclusiveStartKey": {"$exists": False}}, {"TableName": "t"})
    assert not matches({"ExclusiveStartKey": {"$exists": True}}, {"TableName": "t"})


def test_d15_error_status_below_300_and_two_kinds_are_rejected():
    with pytest.raises(MockError, match=">= 300"):
        AwsMock([{**LIST, "error": {"code": "ThrottlingException", "status": 200}}])
    with pytest.raises(MockError, match="not \\['response', 'error'\\]"):
        AwsMock([{**LIST, "response": {}, "error": {"code": "ThrottlingException"}}])


def test_recordings_redact_secrets_and_only_account_ids():
    rec = scrub(
        [
            {
                "response": {
                    "Credentials": {"SecretAccessKey": "s3cr3t", "SessionToken": "tok"},
                    "Arn": "arn:aws:iam::987654321098:role/x",
                    "AccountId": "987654321098",
                    "OrderNo": "555555555555",
                }
            }
        ]
    )
    r = rec[0]["response"]
    assert r["Credentials"] == {"SecretAccessKey": "REDACTED", "SessionToken": "REDACTED"}
    assert r["Arn"] == "arn:aws:iam::123456789012:role/x" and r["AccountId"] == "123456789012"
    assert r["OrderNo"] == "555555555555"  # not an account id: untouched


# -- HTTP -----------------------------------------------------------------------------------------------------
def test_http_d1_hyphen_params_d3_double_start_d4_header_case():
    m = HttpMock(
        [
            {
                "method": "GET",
                "path": "/users/{user-id}/x",
                "json": {"ok": 1},
                "headers": {"content-type": "application/vnd.api+json", "Content-Length": "999"},
            }
        ]
    )
    url = m.url  # starts the server
    with m:  # must not start a second one
        assert m.url == url
        r = requests.get(f"{url}/users/a-b/x", timeout=5)
        assert r.json() == {"ok": 1} and r.headers["Content-Type"] == "application/vnd.api+json"
        assert requests.get(f"{url}/users/a/b/x", timeout=5).status_code == 501  # one segment only


# -- OpenAPI --------------------------------------------------------------------------------------------------
SPEC = {
    "openapi": "3.0.3",
    "paths": {
        "/users/{id}": {
            "get": {
                "responses": {
                    200: {
                        "description": "int key, as YAML gives it",
                        "content": {
                            "application/json; charset=utf-8": {"schema": {"$ref": "#/components/schemas/Node"}}
                        },
                    }
                }
            }
        },
        "/users/me": {
            "get": {
                "responses": {
                    "2XX": {
                        "description": "range",
                        "content": {
                            "application/problem+json": {
                                "schema": {"type": "string", "enum": ["a", "b"], "nullable": True}
                            }
                        },
                    }
                }
            }
        },
        "/n": {"get": {"responses": {"204": {"description": "no body"}}}},
    },
    "components": {
        "schemas": {
            "Node": {
                "type": "object",
                "required": ["n"],
                "properties": {
                    "n": {"type": "integer", "minimum": 5, "exclusiveMinimum": False, "maximum": 6},
                    "x": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1},
                    "left": {"$ref": "#/components/schemas/Node"},
                    "right": {"$ref": "#/components/schemas/Node"},
                },
            }
        }
    },
}


def test_openapi_review_fixes():
    stubs = {e["path"]: e for e in openapi.entries(SPEC)}
    assert 5 <= stubs["/users/{id}"]["json"]["n"] <= 6  # D7: exclusiveMinimum false is not a number
    assert 0 < stubs["/users/{id}"]["json"]["x"] < 1
    assert openapi.check(SPEC, list(stubs.values())) == []  # D5 cycles, D9 int keys, D10 media types
    assert openapi.check(SPEC, [{"method": "GET", "path": "/users/me", "json": None}]) == []  # D6 nullable enum
    assert openapi.check(SPEC, [{"method": "GET", "path": "/users/me", "json": "c"}])  # D8: /me schema, not {id}
    assert "no JSON body" in openapi.check(SPEC, [{"method": "GET", "path": "/n", "status": 204, "json": {}}])[0]


# -- OpenAI ---------------------------------------------------------------------------------------------------
def test_llm_all_of_with_siblings_and_nullable_fields():
    schema = {
        "allOf": [{"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}],
        "properties": {"b": {"type": ["string", "null"]}},
        "required": ["b"],
    }
    s = strict_schema(schema)
    assert set(s["properties"]) == {"a", "b"} and set(s["required"]) == {"a", "b"}
    opt = {"type": "object", "properties": {"c": {"type": ["string", "null"]}, "d": {"type": "string"}}}
    assert _drop_nulls({"c": None, "d": None}, opt) == {"c": None}


def test_llm_ci_flag_false_does_not_allow_calls(monkeypatch, tmp_path):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("MOCKKIT_ALLOW_LLM", "false")
    with pytest.raises(MockError, match="generate it locally"):
        fake({"type": "object"}, 1, tmp_path / "f.json")


def test_llm_reasoning_only_for_the_default_model_and_cache_dir_created(monkeypatch, tmp_path):
    srv = HttpMock(
        [
            {
                "method": "POST",
                "path": "/v1/responses",
                "json": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": json.dumps({"records": [{"a": "x"}]})}],
                        }
                    ],
                },
            }
        ]
    ).start()
    monkeypatch.setenv("OPENAI_BASE_URL", srv.url + "/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("CI", raising=False)
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    assert fake(schema, 1, tmp_path / "new/dir/c.json", model="gpt-4.1-mini") == [{"a": "x"}]
    assert "reasoning" not in srv.calls[0]["json"]
    assert fake(schema, 1, tmp_path / "new/dir/c.json", model="gpt-6-luna") == [{"a": "x"}]  # same key: cached
    assert len(srv.calls) == 1
    srv.stop()
