import json
from pathlib import Path

import jsonschema
import pytest
import requests

from mockkit import Kit, MockError, openapi
from mockkit.cli import main

SPEC = Path(__file__).parent / "specs" / "shop.yaml"


@pytest.fixture(scope="module")
def spec():
    return openapi.load_spec(SPEC)


def test_one_stub_per_operation_examples_first(spec):
    stubs = {(e["method"], e["path"]): e for e in openapi.entries(spec)}
    assert set(stubs) == {("GET", "/users/{id}"), ("GET", "/orders"), ("POST", "/orders"), ("GET", "/health")}
    assert stubs[("POST", "/orders")]["json"]["id"] == "o-1"  # the spec's example wins
    assert stubs[("POST", "/orders")]["status"] == 201
    assert "json" not in stubs[("GET", "/health")]  # 204, no body
    user = stubs[("GET", "/users/{id}")]["json"]
    assert "password" not in user  # writeOnly is not in responses
    assert user["role"] == "admin" and "@" in user["email"]


def test_generated_values_fit_the_schema_and_are_seeded(spec):
    assert openapi.entries(spec, seed=7) == openapi.entries(spec, seed=7)
    assert openapi.entries(spec, seed=7) != openapi.entries(spec, seed=8)
    for seed in range(20):
        assert openapi.check(spec, openapi.entries(spec, seed)) == []
    orders = next(e for e in openapi.entries(spec) if e["path"] == "/orders" and e["method"] == "GET")["json"]
    assert 2 <= len(orders["items"]) <= 5


@pytest.mark.parametrize(
    "stub, needle",
    [
        (
            {
                "method": "GET",
                "path": "/users/1",
                "json": {"id": "3f0b7e0e-1d2c-4a8b-9c3e-0d1f2a3b4c5d", "email": "a@b.c", "role": "boss"},
            },
            "'boss' is not one of",
        ),
        (
            {
                "method": "GET",
                "path": "/users/1",
                "json": {"id": "3f0b7e0e-1d2c-4a8b-9c3e-0d1f2a3b4c5d", "role": "admin"},
            },
            "'email' is a required property",
        ),
        ({"method": "GET", "path": "/orders", "json": {"items": [], "next": None}}, "is too short"),
        ({"method": "DELETE", "path": "/orders", "json": {}}, "is not in the contract"),
        (
            {
                "method": "POST",
                "path": "/orders",
                "status": 201,
                "json": {"id": "o", "total": 1, "status": "NEW", "created_at": "yesterday"},
            },
            "is not a 'date-time'",
        ),
        (
            {"method": "GET", "path": "/users/1", "json": {"id": "x", "email": "a@b.c", "role": "admin"}},
            "is not a 'uuid'",
        ),
        ({"method": "GET", "path": "/users/1", "status": 500}, "status 500 is not documented"),
    ],
)
def test_contract_check_catches_drift(spec, stub, needle):
    problems = openapi.check(spec, [stub])
    assert len(problems) == 1 and needle in problems[0], problems


def test_nullable_30_is_accepted(spec):
    ok = {
        "method": "GET",
        "path": "/users/7",
        "json": {"id": "3f0b7e0e-1d2c-4a8b-9c3e-0d1f2a3b4c5d", "email": "a@b.c", "role": "member", "nickname": None},
    }
    assert openapi.check(spec, [ok]) == []


def test_kit_checks_a_mock_file_against_its_contract(write):
    good = write(
        "good.json",
        {
            "openapi": str(SPEC),
            "http": [
                {
                    "method": "GET",
                    "path": "/users/{id}",
                    "json": {"id": "3f0b7e0e-1d2c-4a8b-9c3e-0d1f2a3b4c5d", "email": "u@example.com", "role": "member"},
                }
            ],
        },
    )
    with Kit(good) as kit:
        assert requests.get(f"{kit.url}/users/9", timeout=5).json()["role"] == "member"
    bad = write("bad.json", {"openapi": str(SPEC), "http": [{"method": "GET", "path": "/users/{id}", "json": {}}]})
    with pytest.raises(MockError, match="breaks its contract"):
        Kit(bad)


def test_cli_generate_then_check(tmp_path, capsys):
    out = tmp_path / "shop_mocks.json"
    assert main(["openapi", str(SPEC), "-o", str(out)]) == 0
    doc = json.loads(out.read_text())
    assert len(doc["http"]) == 4 and (tmp_path / doc["openapi"]).resolve() == SPEC.resolve()
    assert main(["check", str(out)]) == 0
    doc["http"][0]["json"] = {"broken": True}
    out.write_text(json.dumps(doc))
    assert main(["check", str(out)]) == 1
    assert "required property" in capsys.readouterr().out


def test_schema_at_returns_a_self_contained_schema(spec):
    s = openapi.schema_at(spec, "#/components/schemas/Order")
    assert "$ref" not in json.dumps(s)
    jsonschema.Draft202012Validator.check_schema(s)
    with pytest.raises(MockError, match="only local"):
        openapi.schema_at(spec, "other.yaml#/x")
