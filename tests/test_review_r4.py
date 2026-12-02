"""Regressions for the round-4 review findings that reproduced."""

import gzip

import pytest
import requests

from mockkit import HttpMock, MockError, openapi
from mockkit.llm import _drop_nulls, merge_all_of, strict_schema


def spec(schema, components=None, version="3.0.3"):
    return {
        "openapi": version,
        "components": {"schemas": components or {}},
        "paths": {
            "/x": {
                "get": {"responses": {"200": {"description": "", "content": {"application/json": {"schema": schema}}}}}
            }
        },
    }


def check(s, stub):
    return openapi.check(s, [{"path": "/x", **stub}])


U = {
    "type": "object",
    "required": ["id", "pw"],
    "properties": {"id": {"type": "string", "format": "uuid"}, "pw": {"type": "string", "writeOnly": True}},
}


def test_d03_oas30_boolean_exclusive_bounds():
    s = spec({"type": "integer", "minimum": 10, "exclusiveMinimum": True})
    assert check(s, {"json": 10}) and check(s, {"json": 11}) == []
    assert check(spec({"type": "number", "minimum": 0, "exclusiveMinimum": True}), {"json": 0.5}) == []


def test_d04_nullable_ref_accepts_null():
    assert check(spec({"$ref": "#/components/schemas/U", "nullable": True}, {"U": U}), {"json": None}) == []


@pytest.mark.parametrize(
    "schema",
    [
        {"allOf": [{"type": "string", "format": "uuid"}], "description": "non-object allOf"},
        {"type": "array", "minItems": 3, "items": {"type": "integer"}},
        {"type": "string", "minLength": 20},
        {"$ref": "#/components/schemas/U"},  # writeOnly `pw` is required but never in a response
    ],
)
def test_d05_d07_d08_generated_stubs_fit_their_schema(schema):
    s = spec(schema, {"U": U})
    assert openapi.check(s, openapi.entries(s)) == []


def test_d06_text_and_missing_bodies_are_checked():
    s = spec({"type": "object", "required": ["a"]})
    assert "required property" in check(s, {"text": '{"bad": 1}'})[0]
    assert "not JSON" in check(s, {"text": "hello"})[0]
    assert "sends none" in check(s, {})[0]


def test_d09_external_value_example_falls_back_to_schema():
    s = {
        "openapi": "3.1.0",
        "paths": {
            "/x": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "integer"},
                                    "examples": {"e": {"externalValue": "https://x/e.json"}},
                                }
                            },
                        }
                    }
                }
            }
        },
    }
    assert isinstance(openapi.entries(s)[0]["json"], int)


def test_d10_d12_llm_schema_conversion():
    inp = {"allOf": [{"type": "string", "format": "uuid"}], "description": "d"}
    assert merge_all_of(inp)["type"] == "string" and "allOf" in inp  # not object, input untouched
    assert len(strict_schema({"type": ["string", "integer", "null"]})["anyOf"]) == 3
    with pytest.raises(MockError, match="free-form map"):
        strict_schema({"type": "object", "additionalProperties": {"type": "integer"}})


def test_d11_nulls_dropped_inside_a_nullable_object():
    schema = {
        "anyOf": [
            {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "required": ["a"]},
            {"type": "null"},
        ]
    }
    assert _drop_nulls({"a": 1, "b": None}, schema) == {"a": 1}


def test_gzip_request_bodies_and_presigned_sigv4():
    m = HttpMock(
        [
            {
                "method": "POST",
                "path": "/i/_bulk",
                "match": {"body_contains": '"index"'},
                "json": {"errors": False, "items": []},
            },
            {"method": "GET", "path": "/obj", "match": {"sigv4_service": "s3"}, "text": "ok"},
        ]
    )
    with m:
        body = gzip.compress(b'{"index": {"_id": "1"}}\n{"a": 1}\n')
        r = requests.post(f"{m.url}/i/_bulk", data=body, headers={"Content-Encoding": "gzip"}, timeout=5)
        assert r.json()["errors"] is False
        cred = "AKIDEXAMPLE/20261202/ap-southeast-1/s3/aws4_request"
        assert requests.get(f"{m.url}/obj", params={"X-Amz-Credential": cred}, timeout=5).text == "ok"


# -- round-4 core findings ------------------------------------------------------------------------------------
import io  # noqa: E402

import boto3  # noqa: E402

from mockkit import AwsMock, Kit  # noqa: E402
from mockkit.aws import stream_to_json  # noqa: E402
from mockkit.cli import main  # noqa: E402


def test_core_d5_seekable_body_matched_by_content_and_rewound():
    s3 = boto3.client("s3", region_name="ap-southeast-1")
    stub = {"service": "s3", "operation": "PutObject", "match": {"Body": {"a": 1}}, "response": {}}
    with AwsMock([stub]):
        body = io.BytesIO(b'{"a": 1}')
        s3.put_object(Bucket="bkt", Key="k", Body=body)
        assert body.tell() == 0 or body.read() == b""  # botocore consumed it after our rewind
        with pytest.raises(MockError, match="used up|no stub|match.Body"):
            s3.put_object(Bucket="bkt", Key="k", Body=io.BytesIO(b'{"a": 2}'))


def test_core_d8_json_bodies_inline_only_when_bytes_round_trip():
    assert stream_to_json(b'{"a": 1, "b": 2}') == {"a": 1, "b": 2}
    assert stream_to_json(b'{"b": 2, "a": 1}') == '{"b": 2, "a": 1}'  # order kept as text
    assert stream_to_json(b'{"a":1}') == '{"a":1}'  # spacing kept as text


def test_core_d7_unmodeled_real_codes_load_typos_still_fail(write):
    ok = {
        "service": "s3",
        "operation": "GetObject",
        "error": {"code": "InvalidRange", "status": 416, "unmodeled": True},
    }
    AwsMock([ok])
    with pytest.raises(MockError, match="not an error of s3"):
        AwsMock([{**ok, "error": {"code": "InvalidRange", "status": 416}}])
    with pytest.raises(MockError, match="not an error"):
        AwsMock([{**ok, "error": {"code": "200", "status": 416}}])


def test_core_d9_d13_d14_malformed_files(write):
    bad = [
        {"aws": None},
        [],
        {
            "aws": [
                {
                    "service": "dynamodb",
                    "operation": "ListTables",
                    "error": {"code": "ThrottlingException", "status_code": 503},
                }
            ]
        },
        {"http": [{"path": "/", "json": {}, "text": "x"}]},
        {"http": [{"path": "/", "response_file": "missing.json"}]},
    ]
    for i, doc in enumerate(bad):
        with pytest.raises(MockError):
            Kit(write(f"bad{i}.json", doc))


def test_core_d11_iso_timestamp_with_z_matches():
    stub = {
        "service": "cloudwatch",
        "operation": "GetMetricStatistics",
        "match": {"StartTime": "2026-12-02T00:00:00Z"},
        "response": {"Datapoints": []},
    }
    from datetime import datetime, timezone

    with AwsMock([stub]):
        boto3.client("cloudwatch", region_name="ap-southeast-1").get_metric_statistics(
            Namespace="n",
            MetricName="m",
            Period=60,
            Statistics=["Sum"],
            StartTime=datetime(2026, 12, 2, tzinfo=timezone.utc),
            EndTime=datetime(2026, 12, 3, tzinfo=timezone.utc),
        )


def test_core_d4_recorded_secure_string_replays(write):
    from mockkit import HttpMock

    srv = HttpMock([{"method": "POST", "path": "/", "json": {"Version": 1, "Tier": "Standard"}}])
    f = write("ssm.json", {})
    with srv:
        ssm = boto3.client("ssm", region_name="ap-southeast-1", endpoint_url=srv.url)
        with Kit(f, record=True):
            ssm.put_parameter(Name="p", Value="hunter2", Type="SecureString")
    assert "hunter2" not in f.read_text()
    with Kit(f):
        boto3.client("ssm", region_name="ap-southeast-1").put_parameter(Name="p", Value="hunter2", Type="SecureString")


def test_cli_check_validates_aws_stubs(write, capsys):
    good = write(
        "g.json", {"aws": [{"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["tbl"]}}]}
    )
    bad = write("b.json", {"aws": [{"service": "dynamodb", "operation": "ListTables", "response": {"TableNmes": []}}]})
    assert main(["check", str(good)]) == 0 and main(["check", str(bad)]) == 2
