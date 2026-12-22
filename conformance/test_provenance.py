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

# rule -> sha256 of the snapshot as it was on 2026-12-22. Never add or change a line.
FIRST_36 = {
    "dynamodb.batch-get.max-100": "7a77695af1422183812cf92019f78d3167c02750529078d0e468d37544c803f2",
    "dynamodb.batch-write.duplicate-key": "384dc3ab364025ddd9df95ce28d5067573829697860caf2933363ceb4a9d741d",
    "dynamodb.batch-write.max-25": "606ddd9dd548cc227de6cba363ac58fb3ef5aa604fb7c8705a729194083c534a",
    "dynamodb.condition-failed.return-values": "abbb22bf54d2d34c12356f18f432b529616bc69e6eb00836a2ad0b1d0391b84f",
    "dynamodb.empty-set.refused": "10b758d7d8bd78589cd1d6c863b3f86e1cb9d0d3bcf0f3f18f660ef9e3bed3e5",
    "dynamodb.index.consistent-read-refused": "2e9a65a2284e7cddff6a360bb6e217409dee94a45888e2d6e7a4c12a3a148e38",
    "dynamodb.item.max-400kb": "cd2e0b0a39ac99aa1b10bb1f8041e600ee4a7ccd8546ed84fdd5889f327da9ab",
    "dynamodb.put-item.return-all-old": "d4175899fa653e651fc882395bf528707ccf1e51925b3bc46cc2c88866f9382f",
    "dynamodb.region.other-region-client": "8b6460efba8bd6cc2140928431738ff51d833dbb37f8cdac8263485864d2ab79",
    "dynamodb.scan.limit-before-filter": "12420d813a66e76254a6f88bfa8a387f80afc6c652c907ee8a1eb03711fbd8a9",
    "dynamodb.transact-write.cancel-reasons": "133c1fc0b1d63171359d31ba3461801dfd1986c8cf36a039e40467f4ac9c422d",
    "dynamodb.transact-write.max-100": "6508f89faca7834c8e36ac1efc86c75cb1bc15979907920c483cc306c8e0ca35",
    "events.put-events.malformed-detail": "13a5f786a103d865b4f27c1fa6e273bb667f60d1b1fb30e4ef475dbb72a61858",
    "events.put-events.max-10": "63d0402e8726c9435bbccaa2a6a875f08598b193aa6e42e68ecf95c09fba4286",
    "s3.delete-object.missing-key-succeeds": "e20aadcbc4885f8e04b6fb20a01375ab6c6a13dccb66117e929c5684c536412c",
    "s3.get-object.missing-key": "e17260040930b99d9bf3b89df6e6498ca050831dec7d7d7fec591ae2d8792312",
    "s3.list-objects.truncated": "ff638a2712ec71dc449926c45eef74bd2083c0b1eac15f9e8f0321a1a6df1731",
    "s3.multipart.part-too-small": "81e059036bed14bec1403c2c95a95a0275e92f2f9d496c52164e15ccd4c7bee3",
    "sns.delivery.envelope-in-sqs-body": "319e5c7ba1aa89a3727204484b78efa0624fd22da20562608422aadcfeb062e5",
    "sns.delivery.raw-message": "f740263119e69d08c18c7f13a1da8b62d068cb6877e17a586ba81253b092c6fb",
    "sns.filter-policy.drops-message": "20cccf9fd4e69d8890108785592bf786e0b3de74102df7708137647857f3e56a",
    "sns.publish-batch.max-10": "007d03e50573acca7c5439fac2983638dfdb079b13f5e75fd0c7419182c44571",
    "sns.publish-batch.reaches-subscribers": "c679a0a9c14abe0f323e30b2518ea5d4b029ec290ffa6c52e887f2dd34be8f5a",
    "sns.publish.max-bytes": "313f87e716a463f9d684771291628f77de4079a982b1b0e1e5628579254c1341",
    "sqs.batch.max-entries": "3a797df29b84e5d7039ea897393409c794e7b353273bbd95d1936f1c6a0698e5",
    "sqs.batch.partial-failure": "6edda0d636a32f42a79266e00910e41d38414d89c6d23fa32062a0dff34551ca",
    "sqs.dead-letter.after-max-receive": "9ed75a0534d7494ed98dd8cdf94ffef3b19572e8fd96243cef59a0b149ab72fa",
    "sqs.delay.max-900": "2195151e0862b53279ca577eead33b3b9ac9a88a257aad0644ad48ce3cbeaa16",
    "sqs.fifo.dedup-in-5-minutes": "06a4c617e68fa074b510877213c38c47476c25fe44c3eaa9016dfb5808aa24ed",
    "sqs.message.max-bytes": "000e8ee7dec9ff624037290a0959b8c5f880c9cb0ecba0d4f745eda176dd31e0",
    "sqs.queue.missing": "695591236213c59661c9c9de65669c6b3453a432421af23bc6c567ce59ca5693",
    "sqs.receive.max-number": "a902bd66744e977f7d680f653f363f5c7ec799a315ea73875850514076d256e6",
    "sqs.receive.wait-max-20": "50b857b43fddbbb67070f216b604502f223aeaaa6a902f900db2159711190535",
    "sqs.region.other-region-client": "4a6b73dd54bb58080923b1dc9277bea15800ee4a6a4015d7c5d4d7a7b9625369",
    "sqs.visibility.expired-handle": "1cb6db7f0f0cf5dbf1ae2bafd16b134b8882e8aaa58b71282424815a4674e86a",
    "sqs.visibility.message-returns": "1c699f51cdc077d39c8e18a4d42219fbb9c609e4d0ae00c0db8bfe0d5dc4ce3d",
}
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
    """The hashes are here as well: a typed answer needs a change of the snapshot, the list and this test. What stops
    that is the owner's review of a frozen file, and nothing else (docs/conformance.md says so)."""
    old = no_request_ids()
    assert len(FIRST_36) == 36
    assert old.items() <= FIRST_36.items(), "a snapshot joined the list or changed its hash: record it on AWS instead"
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
