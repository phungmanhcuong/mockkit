"""The OpenAI path, tested offline: the fake OpenAI server is itself a mockkit HttpMock."""

import json

import pytest

from mockkit import HttpMock, MockError
from mockkit.cli import main
from mockkit.llm import fake, strict_schema

SCHEMA = {
    "type": "object",
    "required": ["id", "name", "price"],
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "name": {"type": "string", "minLength": 2},
        "price": {"type": "number", "minimum": 0},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
}
GOOD = [
    {"id": "3f0b7e0e-1d2c-4a8b-9c3e-0d1f2a3b4c5d", "name": "Kettle", "price": 19.9, "tags": None},
    {"id": "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d", "name": "Ünïcode lamp", "price": 0, "tags": ["x"]},
]


def reply(records, status="completed"):
    return {
        "status": status,
        "usage": {"input_tokens": 100, "output_tokens": 50},
        "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"records": records})}]},
        ],
    }


@pytest.fixture
def openai(monkeypatch):
    def start(*bodies):
        srv = HttpMock(
            [
                {
                    "method": "POST",
                    "path": "/v1/responses",
                    "times": 1,
                    "match": {"headers": {"Authorization": "Bearer sk-test"}},
                    "json": b,
                }
                for b in bodies
            ]
        ).start()
        monkeypatch.setenv("OPENAI_BASE_URL", srv.url + "/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.delenv("CI", raising=False)
        return srv

    yield start


def test_strict_schema_closes_objects_and_makes_optionals_nullable():
    s = strict_schema(SCHEMA)
    assert s["required"] == ["id", "name", "price", "tags"] and s["additionalProperties"] is False
    assert s["properties"]["tags"]["anyOf"][1] == {"type": "null"}
    assert "minLength" not in s["properties"]["name"] and s["properties"]["id"]["format"] == "uuid"
    merged = strict_schema(
        {
            "allOf": [
                {"properties": {"a": {"type": "string"}}, "required": ["a"]},
                {"properties": {"b": {"oneOf": [{"type": "integer"}]}}},
            ]
        }
    )
    assert merged["properties"]["b"]["anyOf"][0]["anyOf"] == [{"type": "integer"}]


def test_calls_once_then_reads_the_cache(openai, tmp_path):
    srv = openai(reply(GOOD))
    cache = tmp_path / "fake.json"
    first = fake(SCHEMA, 2, cache)
    assert first[0] == {k: v for k, v in GOOD[0].items() if k != "tags"}  # optional null dropped
    req = srv.calls[0]["json"]
    assert req["store"] is False and req["model"] == "gpt-6-luna" and req["reasoning"] == {"effort": "none"}
    assert req["text"]["format"]["strict"] is True
    assert fake(SCHEMA, 2, cache) == first and len(srv.calls) == 1  # served from the cache
    assert "sk-test" not in cache.read_text()
    srv.stop()


@pytest.mark.parametrize(
    "body, needle",
    [
        (reply([{**GOOD[0], "name": "x"}, GOOD[1]]), "is too short"),  # minLength enforced after the call
        (reply([{**GOOD[0], "id": "not-a-uuid"}, GOOD[1]]), "is not a 'uuid'"),
        (reply(GOOD[:1]), "1 of 2 records"),
        (reply(GOOD, status="incomplete"), "incomplete"),
        (
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}]},
            "refused",
        ),
    ],
)
def test_bad_model_output_is_never_cached(openai, tmp_path, body, needle):
    srv = openai(body)
    with pytest.raises(MockError, match=needle):
        fake(SCHEMA, 2, tmp_path / "fake.json")
    assert not (tmp_path / "fake.json").exists()
    srv.stop()


def test_ci_never_calls_the_model(monkeypatch, tmp_path):
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("MOCKKIT_ALLOW_LLM", raising=False)
    with pytest.raises(MockError, match="generate it locally"):
        fake(SCHEMA, 2, tmp_path / "f.json")


def test_missing_key_and_http_error(monkeypatch, tmp_path, openai):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(MockError, match="OPENAI_API_KEY is not set"):
        fake(SCHEMA, 2, tmp_path / "f.json")
    srv = openai()  # no stub -> 501 from the fake
    with pytest.raises(MockError, match="OpenAI 501"):
        fake(SCHEMA, 2, tmp_path / "f.json")
    srv.stop()


def test_cli_fake_from_openapi_pointer(openai, tmp_path, write):
    spec = write("s.json", {"openapi": "3.1.0", "components": {"schemas": {"P": SCHEMA}}})
    srv = openai(reply(GOOD))
    assert (
        main(
            [
                "fake",
                str(spec),
                "--pointer",
                "#/components/schemas/P",
                "--count",
                "2",
                "--cache",
                str(tmp_path / "c.json"),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "fake",
                str(spec),
                "--pointer",
                "#/components/schemas/P",
                "--count",
                "3",
                "--cache",
                str(tmp_path / "c.json"),
            ]
        )
        == 2
    )  # no stub left -> error exit
    srv.stop()
