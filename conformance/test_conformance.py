"""The compare run (roadmap 2.1): every case runs against mockkit with moto and what it observed must equal the
stored AWS snapshot, unless `known-differences.json` lists the difference. Needs no AWS."""

import json

import pytest

from conformance import cases as _cases  # noqa: F401
from conformance.framework import (
    CASES,
    SNAPSHOTS,
    MotoTarget,
    differences,
    known_differences,
    observe_case,
    read_snapshot,
    services_of,
)

RULES = sorted(CASES)


def listed(rule: str, name: str) -> dict | None:
    return next(
        (
            k
            for k in known_differences()
            if k["rule"] == rule and k["target"] == "mockkit-moto" and k["observation"] == name
        ),
        None,
    )


def test_every_case_has_an_aws_snapshot_and_every_snapshot_a_case():
    on_disk = {p.stem for p in SNAPSHOTS.glob("*.json")}
    assert on_disk == set(RULES), (
        f"cases without a snapshot: {set(RULES) - on_disk}; snapshots without a case: {on_disk - set(RULES)}"
    )


@pytest.mark.parametrize("rule", RULES)
def test_a_snapshot_was_made_by_this_case_body(rule):
    snap = read_snapshot(rule)
    assert snap["header"]["case_hash"] == CASES[rule].hash(), "the case changed: record it again on AWS"
    assert snap["header"]["date"] and snap["header"]["botocore"] and snap["header"]["region"]


@pytest.mark.parametrize("rule", RULES)
def test_mockkit_with_moto_answers_as_aws_did(rule):
    c = CASES[rule]
    snap = read_snapshot(rule)
    seen = observe_case(c, MotoTarget(services_of(c)))
    unexplained = []
    for line in differences(c, snap["observed"], seen):
        name = line.split(":", 1)[0]
        if listed(rule, name) is None:
            unexplained.append(line)
    assert not unexplained, (
        f"{rule}: mockkit differs from AWS and known-differences.json does not say so:\n" + "\n".join(unexplained)
    )


def test_every_known_difference_still_differs():
    """A listed difference that no longer exists must be removed: the file may not hold excuses."""
    stale = []
    for k in known_differences():
        c = CASES[k["rule"]]
        seen = observe_case(c, MotoTarget(services_of(c)))
        names = {line.split(":", 1)[0] for line in differences(c, read_snapshot(k["rule"])["observed"], seen)}
        if k["observation"] not in names:
            stale.append(f"{k['rule']}/{k['observation']}")
    assert not stale, f"no longer different, remove from known-differences.json: {stale}"


def test_the_known_differences_have_reason_owner_and_date():
    for k in known_differences():
        assert {"rule", "target", "observation", "differs", "reason", "owner", "since"} <= set(k), k
        assert k["rule"] in CASES, k


def test_the_compare_run_fails_when_a_snapshot_value_is_edited():
    """Must-fail check of roadmap 2.1: change one value of a snapshot and the compare sees a difference."""
    c = CASES["sns.publish-batch.max-10"]
    seen = observe_case(c, MotoTarget(services_of(c)))
    edited = json.loads(json.dumps(read_snapshot(c.rule)["observed"]))
    assert differences(c, edited, seen) == []
    edited["batch_of_11"]["code"] = "SomethingElse"
    assert differences(c, edited, seen) != []
