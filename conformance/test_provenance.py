"""Where a snapshot came from: AWS's request ids for every call, and the workflow run. The first 36 have none; they are
listed with the hash of the file, so the list cannot take in a new or changed snapshot."""

import copy
import json

import pytest

from conformance import cases as _cases  # noqa: F401
from conformance import framework, record
from conformance.framework import (
    CASES,
    SNAPSHOTS,
    AwsTarget,
    file_hash,
    no_request_ids,
    provenance_problems,
    read_snapshot,
)

RULE = "dynamodb.scan.limit-before-filter"
SHA = "0123456789abcdef0123456789abcdef01234567"
RUN = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_RUN_ID": "4242",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_SERVER_URL": "https://github.com",
    "GITHUB_REPOSITORY": "phungmanhcuong/mockkit",
    "GITHUB_WORKFLOW_REF": "phungmanhcuong/mockkit/.github/workflows/conformance-record.yml@refs/heads/main",
    "GITHUB_SHA": SHA,
}


def unproven(folder, grandfathered):
    """The snapshots of a folder a reader cannot check with AWS."""
    out = {}
    for path in folder.glob("*.json"):
        problems = provenance_problems(json.loads(path.read_text(encoding="utf-8")))
        if problems and grandfathered.get(path.stem) != file_hash(path):
            out[path.stem] = problems
    return out


def test_every_snapshot_has_request_ids_unless_it_is_one_of_the_first_36():
    assert unproven(SNAPSHOTS, no_request_ids()) == {}


def test_the_list_of_snapshots_without_request_ids_only_shrinks():
    old = no_request_ids()
    assert len(old) <= 36
    for rule in old:
        snap = read_snapshot(rule)
        assert snap is not None, f"{rule}: no such snapshot, remove it from no-request-ids.json"
        assert "requests" not in snap["header"], f"{rule}: has request ids now, remove it from no-request-ids.json"
        assert snap["header"]["date"] == "2026-12-20", f"{rule}: recorded after request ids were kept"


def test_a_request_id_is_used_once_in_all_snapshots():
    """A header copied from another snapshot shows here."""
    ids = [
        r["request_id"]
        for p in SNAPSHOTS.glob("*.json")
        for r in json.loads(p.read_text(encoding="utf-8"))["header"].get("requests", [])
    ]
    assert len(set(ids)) == len(ids)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """Recording writes here, and the calls go to moto (which also gives request ids)."""
    from moto import mock_aws

    for name in ("SNAPSHOTS", "WAITING", "NO_REQUEST_IDS"):
        monkeypatch.setattr(framework, name, tmp_path / getattr(framework, name).name)
    (tmp_path / "aws").mkdir()
    framework.WAITING.write_text(json.dumps([{"rule": RULE}, {"rule": "another"}]))
    framework.NO_REQUEST_IDS.write_text(json.dumps([{"rule": RULE, "sha256": "x"}]))
    for k in RUN:
        monkeypatch.delenv(k, raising=False)
    with mock_aws():
        yield tmp_path / "aws"


def test_recording_keeps_the_request_id_of_every_call_and_who_recorded(folder, monkeypatch, capsys):
    assert record.main([RULE]) == 0
    head = read_snapshot(RULE)["header"]
    calls = [(r["phase"], r["call"]) for r in head["requests"]]
    assert calls[0] == ("set-up", "dynamodb.CreateTable") and calls[-1] == ("clean-up", "dynamodb.DeleteTable")
    assert calls.count(("case", "dynamodb.PutItem")) == 5 and ("case", "dynamodb.Scan") in calls
    assert all(r["request_id"] and r["region"] == "us-east-1" for r in head["requests"])
    assert head["recorded_by"] == "by-hand" and "run" not in head
    assert head["case_hash"] == CASES[RULE].hash() and head["setup_hash"] == CASES[RULE].setup_hash()
    assert unproven(folder, {}) == {}
    assert f"sha256={file_hash(folder / f'{RULE}.json')} observations: new" in capsys.readouterr().out

    for k, v in RUN.items():
        monkeypatch.setenv(k, v)
    assert record.main([RULE]) == 0
    head = read_snapshot(RULE)["header"]
    assert head["recorded_by"] == "workflow" and head["run"]["commit"] == SHA
    assert head["run"]["url"] == "https://github.com/phungmanhcuong/mockkit/actions/runs/4242"
    assert "observations: same" in capsys.readouterr().out


def test_a_recorded_rule_leaves_both_lists(folder):
    assert record.main([RULE]) == 0
    assert list(framework.waiting()) == ["another"] and no_request_ids() == {}


def test_s3_calls_also_keep_the_second_id(folder):
    target = AwsTarget()
    client = target.client("s3")
    client.meta.events.emit(
        "after-call.s3.GetObject",
        parsed={
            "ResponseMetadata": {"RequestId": "79104EXAMPLEB723", "HostId": "IOWQ4fDEXAMPLEQM+ey7N9WgVhSnQ6JEXAMPLE"}
        },
        model=client.meta.service_model.operation_model("GetObject"),
    )
    assert target.requests[0]["request_id"] == "79104EXAMPLEB723" and target.requests[0]["host_id"].startswith("IOWQ4")


def test_a_snapshot_without_request_ids_fails(folder):
    """The defect this guards against: a snapshot written by hand, or recorded and then edited to lose its origin."""
    with pytest.raises(ValueError, match="no request id"):
        framework.write_snapshot(CASES[RULE], {"count": 0}, [])
    assert record.main([RULE]) == 0
    path = folder / f"{RULE}.json"
    good = json.loads(path.read_text())
    assert unproven(folder, {}) == {}

    def without(change):
        doc = copy.deepcopy(good)
        change(doc["header"])
        path.write_text(json.dumps(doc))
        return unproven(folder, {}).get(RULE, [])

    assert any("no request id" in p for p in without(lambda h: h.pop("requests")))
    assert any("without its id" in p for p in without(lambda h: h["requests"][0].update(request_id="")))
    assert any("twice" in p for p in without(lambda h: h["requests"].append(h["requests"][0])))
    assert any("recorded_by" in p for p in without(lambda h: h.pop("recorded_by")))
    assert any("run id" in p for p in without(lambda h: h.update(recorded_by="workflow")))
    assert without(lambda h: h.pop("setup_hash")) == ["no setup_hash"]


def test_an_old_snapshot_that_changed_in_any_way_needs_request_ids(tmp_path):
    rule = "sqs.queue.missing"
    copied = tmp_path / f"{rule}.json"
    text = (SNAPSHOTS / f"{rule}.json").read_text(encoding="utf-8")
    copied.write_text(text)
    assert unproven(tmp_path, no_request_ids()) == {}
    copied.write_text(text.replace('"status": 400', '"status": 404'))
    assert rule in unproven(tmp_path, no_request_ids())


def test_recording_refuses_an_endpoint_that_is_not_aws(folder, monkeypatch, capsys):
    monkeypatch.setenv("AWS_ENDPOINT_URL_SQS", "http://localhost:4566")
    assert record.main([RULE]) == 1
    assert "somewhere else than AWS" in capsys.readouterr().out and not list(folder.iterdir())
