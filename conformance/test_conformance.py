"""The compare run (roadmap 2.1): every recorded case runs against mockkit with moto, with stubs, as a flow and with
the service simulators, and what it observed must equal the stored AWS snapshot, unless
`known-differences.json` lists the difference. Needs no AWS."""

import json
from functools import cache

import pytest

from conformance import cases as _cases  # noqa: F401
from conformance.flow_mode import BODIES, flow_target
from conformance.framework import (
    CASES,
    FLOW,
    MODES,
    MOTO,
    NOT_APPLICABLE,
    SIMULATORS,
    SNAPSHOTS,
    STUB,
    MotoTarget,
    SimulatorsTarget,
    check_against_known,
    compare,
    differences,
    known_differences,
    message_differences,
    not_applicable,
    observe_case,
    other_messages,
    read_snapshot,
    services_of,
    verdict,
    waiting,
)
from conformance.stub_mode import PLANS, StubTarget

RULES = sorted(CASES)
RECORDED = [r for r in RULES if r not in waiting()]


def compared(target: str) -> list[str]:
    """The recorded rules a mode runs: all it does not call n.a., and in stub mode those with a plan all the same (the
    status is compared although the rule is not)."""
    return [r for r in RECORDED if not not_applicable(r, target) or (target == STUB and r in PLANS)]


@cache
def seen_by(rule: str, target: str) -> dict:
    c = CASES[rule]
    if target == MOTO:
        return observe_case(c, MotoTarget(services_of(c)))
    if target == SIMULATORS:
        return observe_case(c, SimulatorsTarget(services_of(c)))
    if target == STUB:
        return observe_case(c, StubTarget(c, read_snapshot(rule)["observed"]))
    t = flow_target(rule, services_of(c))
    seen = observe_case(c, t, BODIES.get(rule))
    assert t.story._consumers, f"{rule}: no consumer took part, so this says nothing about flows"
    return seen


def own(rule: str, target: str) -> tuple | None:
    return PLANS[rule].own if target == STUB else None


def found(rule: str, target: str) -> dict:
    return compare(CASES[rule], read_snapshot(rule)["observed"], seen_by(rule, target), own(rule, target))


def test_every_case_has_an_aws_snapshot_or_is_listed_as_waiting_and_every_snapshot_has_a_case():
    on_disk = {p.stem for p in SNAPSHOTS.glob("*.json")}
    assert not on_disk & set(waiting()), "recorded: remove these from waiting-for-aws.json"
    assert on_disk | set(waiting()) == set(RULES), (
        f"cases without a snapshot: {set(RULES) - on_disk - set(waiting())}; "
        f"without a case: {(on_disk | set(waiting())) - set(RULES)}"
    )


@pytest.mark.parametrize("rule", RECORDED)
def test_a_snapshot_was_made_by_this_case_body(rule):
    snap = read_snapshot(rule)
    assert snap["header"]["case_hash"] == CASES[rule].hash(), "the case changed: record it again on AWS"
    if "setup_hash" in snap["header"]:  # test_provenance.py: every snapshot with request ids has one
        assert snap["header"]["setup_hash"] == CASES[rule].setup_hash(), "its set-up or a helper changed: record again"
    assert snap["header"]["date"] and snap["header"]["botocore"] and snap["header"]["region"]


@pytest.mark.parametrize("rule", compared(MOTO))
def test_mockkit_with_moto_answers_as_aws_did(rule):
    assert not check_against_known(rule, MOTO, found(rule, MOTO))


@pytest.mark.parametrize("rule", compared(SIMULATORS))
def test_mockkit_with_the_simulators_answers_as_aws_did(rule):
    assert not check_against_known(rule, SIMULATORS, found(rule, SIMULATORS))


@pytest.mark.parametrize("rule", compared(STUB))
def test_mockkit_with_stubs_does_as_aws_did(rule):
    assert not check_against_known(rule, STUB, found(rule, STUB))


@pytest.mark.parametrize("rule", compared(FLOW))
def test_a_flow_consumer_is_handed_what_aws_delivered(rule):
    assert not check_against_known(rule, FLOW, found(rule, FLOW))


def test_every_known_difference_still_differs():
    """A listed difference that no longer exists must be removed: the file may not hold excuses."""
    stale = [
        f"{k['rule']}/{k['target']}/{k['observation']}"
        for k in known_differences()
        if k["observation"] not in found(k["rule"], k["target"])
    ]
    assert not stale, f"no longer different, remove from known-differences.json: {stale}"


@pytest.mark.parametrize("target", MODES)
def test_an_error_text_that_is_not_awss_is_listed_so_equal_is_true_as_written(target):
    """It fails nothing by itself: the page then says "equal, other text" and shows both."""
    here = {
        (rule, name): got
        for rule in compared(target)
        for name, (_, got) in message_differences(
            read_snapshot(rule)["observed"], seen_by(rule, target), own(rule, target)
        ).items()
    }
    assert here == {(k["rule"], k["observation"]): k["text"] for k in other_messages(target=target)}
    assert all(k["reason"] for k in other_messages(target=target))


def test_a_changed_error_text_in_a_snapshot_is_seen():
    """Must-fail check of the text comparison; code and status alone would call this equal."""
    rule = "sqs.queue.missing"
    aws = json.loads(json.dumps(read_snapshot(rule)["observed"]))
    assert message_differences(aws, seen_by(rule, MOTO)) == {}
    aws["get_url"]["message"] = "Something else."
    assert list(message_differences(aws, seen_by(rule, MOTO))) == ["get_url"]
    assert compare(CASES[rule], aws, seen_by(rule, MOTO)) == {}


def test_the_known_differences_have_reason_owner_and_date():
    keys = [(k["rule"], k["target"], k["observation"]) for k in known_differences()]
    assert len(set(keys)) == len(keys)
    for k in known_differences():
        assert {"rule", "target", "observation", "differs", "sees", "reason", "owner", "since"} == set(k), k
        assert all(k[x] for x in ("differs", "reason", "owner", "since")), k
        assert k["rule"] in compared(k["target"]), f"{k}: nothing is compared there, so nothing can differ"


def test_no_rule_is_silent_in_any_mode():
    """equal, differs, n.a. with a reason, or waiting. `equal` is only said where a comparison runs."""
    listed = [(g["target"], r) for g in json.loads(NOT_APPLICABLE.read_text(encoding="utf-8")) for r in g["rules"]]
    assert len(set(listed)) == len(listed), "a rule is listed twice for one mode"
    assert {t for t, _ in listed} <= set(MODES) and {r for _, r in listed} <= set(RULES)
    for target in MODES:
        for rule in RULES:
            said = verdict(rule, target)
            assert said != "equal" or rule in compared(target)
            assert said != "n.a." or len(not_applicable(rule, target)) > 20
            assert said == "n.a." or target != STUB or rule in PLANS, f"{rule}: write a plan or say why not"


def test_the_compare_run_fails_when_a_snapshot_value_is_edited():
    """Must-fail check of roadmap 2.1: change one value of a snapshot and the compare sees a difference."""
    c = CASES["sns.publish-batch.max-10"]
    seen = observe_case(c, MotoTarget(services_of(c)))
    edited = json.loads(json.dumps(read_snapshot(c.rule)["observed"]))
    assert differences(c, edited, seen) == []
    edited["batch_of_11"]["code"] = "SomethingElse"
    assert differences(c, edited, seen) != []


@pytest.mark.parametrize("target", [m for m in MODES if known_differences(target=m)])  # flow and simulators have none
def test_the_known_differences_excuse_only_what_they_list(target):
    """Must-fail check of the list, in each mode that has one: an unlisted, a changed and a gone difference."""
    k = known_differences(target=target)[0]
    rule, name = k["rule"], k["observation"]
    listed = {x["observation"]: ("AWS", x["sees"]) for x in known_differences(rule, target)}
    assert check_against_known(rule, target, listed) == []
    assert "not listed: extra" in check_against_known(rule, target, {**listed, "extra": (1, 2)})[0]
    assert "another difference" in check_against_known(rule, target, {**listed, name: ("AWS", "something new")})[0]
    gone = {n: v for n, v in listed.items() if n != name}
    assert check_against_known(rule, target, gone) == [f"no longer differs, remove the entry: {name}"]
