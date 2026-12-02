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
