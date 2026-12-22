"""Stub mode may only call equal what mockkit did itself. The proof: change the value in the snapshot, build the stubs
from the changed snapshot, run again. If the two are still equal, the value travelled through the stub."""

import copy

import pytest

from conformance import cases as _cases  # noqa: F401
from conformance.framework import CASES, STUB, compare, known_differences, observe_case, read_snapshot, waiting
from conformance.stub_mode import PLANS, Plan, StubTarget


def other(value):
    """Another value of the same kind, so that a stub built from it still loads."""
    if isinstance(value, bool) or value is None:
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, str):
        return "error" if value == "ok" else f"{value}X"
    if isinstance(value, list):
        return [*value, "X"]
    return {k: other(v) for k, v in value.items()}


def edited(aws, path):
    aws = copy.deepcopy(aws)
    name, _, key = path.partition(".")
    if key:
        aws[name][key] = other(aws[name][key])
    else:
        aws[name] = other(aws[name])
    return aws


def is_an_echo(rule, path):
    c, aws = CASES[rule], edited(read_snapshot(rule)["observed"], path)
    return not compare(c, aws, observe_case(c, StubTarget(c, aws)), (path,))


OWN = [(r, path) for r, plan in sorted(PLANS.items()) if r not in waiting() for path in plan.own]


@pytest.mark.parametrize("rule, path", OWN, ids=[f"{r}/{p}" for r, p in OWN])
def test_what_is_compared_is_not_the_stub_echoing_the_snapshot(rule, path):
    assert not is_an_echo(rule, path)


def test_an_echo_is_found(monkeypatch):
    """Must-fail check: a plan that copies the status from the snapshot is caught."""
    rule = "s3.get-object.missing-key"
    stubs = [
        lambda aws: {
            "service": "s3",
            "operation": "GetObject",
            "error": {k: aws["get"][k] for k in ("code", "status")},
        },
        lambda aws: {"service": "s3", "operation": "HeadObject", "error": {"code": "404"}},
    ]
    monkeypatch.setitem(PLANS, rule, Plan(("get.status",), lambda aws: [s(aws) for s in stubs]))
    assert is_an_echo(rule, "get.status")


def test_an_answer_the_stub_gave_is_never_listed_as_a_difference_of_mockkit():
    for k in known_differences(target=STUB):
        assert k["observation"] in PLANS[k["rule"]].own, k
