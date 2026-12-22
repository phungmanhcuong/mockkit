"""The cases nobody recorded on AWS yet: their bodies and their set-up run here, so that the first run on AWS does not
fail on a typing mistake. What they saw is compared with nothing: only AWS can say whether it is right."""

import contextlib
import json

import boto3
import pytest

from conformance import cases as _cases  # noqa: F401
from conformance import framework, record
from conformance.flow_mode import BODIES, flow_target
from conformance.framework import (
    CASES,
    FLOW,
    MODES,
    MOTO,
    STUB,
    AwsTarget,
    MotoTarget,
    not_applicable,
    observe_case,
    services_of,
    waiting,
)
from conformance.stub_mode import StubTarget

RUNS = [(rule, target) for rule, row in waiting().items() for target in row["ran_on"]]

# What the documentation says and a mode already shows. It is here to check that the body measures the thing it is
# about; it is no substitute for the snapshot.
DOCUMENTED = {
    ("dynamodb.query.empty-page-with-key", MOTO): {"first_count": 0, "first_has_key": True, "second_items": ["s2"]},
    ("events.rule.pattern-selects", MOTO): {"delivered": ["match"]},
    ("s3.event.copy", MOTO): {"events": [["from", "ObjectCreated:Put"], ["to", "ObjectCreated:Copy"]]},
    ("s3.event.delete", MOTO): {"removed": [[k, "ObjectRemoved:Delete"] for k in "abc"]},
    ("sqs.delay.hides-message", MOTO): {"at_once": 0, "after_the_delay": ["later"]},
    ("sqs.delay.hides-message", FLOW): {"at_once": 0, "after_the_delay": ["later"]},
    ("sqs.fifo.group-blocked-while-in-flight", MOTO): {
        "first": ["g1"],
        "while_g1_is_in_flight": ["h1"],
        "after_g1_is_deleted": ["g2"],
    },
    ("sqs.fifo.group-blocked-while-in-flight", FLOW): {
        "first": ["g1"],
        "while_g1_is_in_flight": ["h1"],
        "after_g1_is_deleted": ["g2"],
    },
    ("lambda.invoke.function-error-is-200", STUB): {"status": 200, "error_type": "ValueError", "error_message": "boom"},
    ("lambda.invoke.event-is-202", STUB): {"status": 202, "payload_bytes": 0, "function_error": None},
    ("lambda.invoke.dry-run-is-204", STUB): {"status": 204, "payload_bytes": 0},
    ("lambda.sqs.batch-of-several-records", FLOW): {
        "several_records_in_one_event": True,
        "never_over_the_batch_size": True,
        "every_message_handled": True,
    },
    ("lambda.sqs.whole-batch-returns", FLOW): {
        "receives_of_the_failing_message": [1, 2],
        "receives_of_the_others_in_its_batch": [[1, 2]],
    },
    ("lambda.sqs.batch-item-failures", FLOW): {
        "receives_of_the_listed_message": [1, 2],
        "receives_of_the_others_in_its_batch": [[1]],
    },
    ("lambda.context.fields", FLOW): {"function_name": True, "memory_limit_in_mb": "128", "log_group_name": True},
}


def test_a_waiting_case_says_where_it_ran():
    for rule, row in waiting().items():
        assert {"rule", "since", "ran_on", "note"} == set(row), row
        assert row["ran_on"] == [m for m in MODES if not not_applicable(rule, m)], row
        assert CASES[rule].source.startswith("https://docs.aws.amazon.com/")


@pytest.mark.parametrize("rule, target", RUNS)
def test_the_body_of_a_waiting_case_runs(rule, target):
    c = CASES[rule]
    if target == STUB:
        seen = observe_case(c, StubTarget(c, {}))
    elif target == FLOW:
        seen = observe_case(c, flow_target(rule, services_of(c)), BODIES.get(rule))
    else:
        seen = observe_case(c, MotoTarget(services_of(c)))
    assert seen
    expected = DOCUMENTED.get((rule, target), {}) if rule in waiting() else {}
    assert {k: seen.get(k) for k in expected} == expected


def test_a_flows_own_body_sees_the_same_observations_as_the_case():
    """`@flow` may look another way, not at something else."""
    rule = "sqs.fifo.group-blocked-while-in-flight"
    c = CASES[rule]
    a = observe_case(c, MotoTarget(services_of(c)))
    b = observe_case(c, flow_target(rule, services_of(c)), BODIES[rule])
    assert set(a) == set(b)


@pytest.mark.parametrize("need", ["sorted_table", "bucket_queue", "rule_queue", "function", "poller", "partial_poller"])
def test_the_set_up_works_and_leaves_nothing(need, monkeypatch):
    """The AWS set-up itself, against moto with its Lambda that runs no function (`use_docker: False`)."""
    from moto import mock_aws

    monkeypatch.setattr(AwsTarget, "propagate", lambda self, seconds: None)
    with mock_aws(config={"lambda": {"use_docker": False}}):
        trust = {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}
        role = boto3.client("iam", region_name="us-east-1").create_role(
            RoleName="r", AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [trust]})
        )
        monkeypatch.setenv("CONFORMANCE_FUNCTION_ROLE_ARN", role["Role"]["Arn"])
        target = AwsTarget()
        with contextlib.closing(target):
            assert target.resource(need)
            made = {r["call"] for r in target.requests}
        look = AwsTarget()
        left = [
            look.client("lambda").list_functions()["Functions"],
            look.client("lambda").list_event_source_mappings()["EventSourceMappings"],
            look.client("sqs").list_queues().get("QueueUrls", []),
            look.client("events").list_rules()["Rules"],
            look.client("s3").list_buckets()["Buckets"],
            look.client("dynamodb").list_tables()["TableNames"],
        ]
    assert left == [[], [], [], [], [], []], made


def test_a_lambda_case_without_the_role_says_what_to_set(monkeypatch):
    monkeypatch.delenv("CONFORMANCE_FUNCTION_ROLE_ARN", raising=False)
    with pytest.raises(RuntimeError, match="CONFORMANCE_FUNCTION_ROLE_ARN.*AWS-SETUP"):
        AwsTarget().resource("function")


def test_the_setup_hash_sees_the_set_up_the_helpers_and_the_function(monkeypatch, tmp_path):
    case = CASES["lambda.sqs.whole-batch-returns"]
    before = case.setup_hash()
    probe = tmp_path / "probe.py"
    probe.write_text((framework.FUNCTIONS / "probe.py").read_text(encoding="utf-8") + "\n# changed\n")
    with monkeypatch.context() as m:
        m.setattr(framework, "FUNCTIONS", tmp_path)
        assert case.setup_hash() != before
    names: dict = {}
    framework._sources(case.fn, names)
    framework._sources(framework.RESOURCES["poller"][0], names)
    assert {"_failing_batch", "_send", "_reports", "_receives", "_poller", "_function", "_queue"} <= set(names)
    assert CASES["s3.event.copy"].setup_hash() != CASES["events.rule.pattern-selects"].setup_hash()


def test_lambda_cases_are_skipped_and_named_while_their_role_is_missing(tmp_path, monkeypatch, capsys):
    """The weekly run goes on recording the others; the skipped ones stay in the list of waiting cases."""
    monkeypatch.delenv("CONFORMANCE_FUNCTION_ROLE_ARN", raising=False)
    monkeypatch.setattr(
        record, "CASES", {r: CASES[r] for r in ("dynamodb.scan.limit-before-filter", "lambda.invoke.event-is-202")}
    )
    monkeypatch.setattr(record, "write_snapshot", lambda c, observed, requests: tmp_path / f"{c.rule}.json")
    monkeypatch.setattr(record, "file_hash", lambda path: "x")
    monkeypatch.setattr(record, "observe_case", lambda c, target: {})
    assert record.main([]) == 0
    out = capsys.readouterr().out
    assert "skipped lambda.invoke.event-is-202: CONFORMANCE_FUNCTION_ROLE_ARN" in out
    assert "wrote dynamodb.scan.limit-before-filter.json" in out and "wrote lambda" not in out
