"""Design H: "Retries record the backoff the SDK asked for (`kit.calls[...].waited`) without sleeping, so a test can
assert 'gave up after 3 attempts and would have waited about 3 seconds'". The seconds are botocore's own, from the
retry handler of the client's retry mode (https://docs.aws.amazon.com/boto3/latest/guide/retries.html)."""

import random
import time

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

from mockkit import Kit

R = "us-east-1"
THROTTLED = {"error": {"code": "ThrottlingException", "message": "slow down", "status": 400}}


def client(service, mode, attempts):
    return boto3.client(service, region_name=R, config=Config(retries={"mode": mode, "total_max_attempts": attempts}))


def kit_with(*stubs):
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": [{"service": "sqs", "operation": "ListQueues", **s} for s in stubs]})
    return kit


@pytest.mark.parametrize("mode", ["legacy", "standard"])
def test_a_client_that_gives_up_after_three_attempts_would_have_waited_three_seconds(mode, monkeypatch):
    monkeypatch.setattr(random, "random", lambda: 1.0)  # the jitter at its most: 1 s, then 2 s
    kit = kit_with(THROTTLED)
    sqs = client("sqs", mode, 3)
    started = time.monotonic()
    with kit, pytest.raises(ClientError, match="slow down"):
        sqs.list_queues()
    assert time.monotonic() - started < 1  # nothing slept
    assert [c.attempt for c in kit.calls] == [1, 2, 3]
    waited = [c.waited for c in kit.calls]
    assert waited[0] == 0 and waited == sorted(waited) and 0 < waited[2] <= 3.0
    if mode == "legacy":
        assert waited == [0, 1.0, 3.0]


def test_the_wait_is_the_one_botocore_asks_for():
    """DynamoDB's own table in botocore (`_retry.json`) starts at 0.05 s without jitter."""
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": [{"service": "dynamodb", "operation": "ListTables", **THROTTLED}]})
    with kit, pytest.raises(ClientError):
        client("dynamodb", "legacy", 4).list_tables()
    assert [round(c.waited, 3) for c in kit.calls] == [0, 0.05, 0.15, 0.35]


def test_a_throttle_followed_by_a_success_shows_its_wait_and_the_next_call_starts_again():
    kit = kit_with({**THROTTLED, "times": 1}, {"response": {}})
    with kit:
        sqs = client("sqs", "legacy", 3)
        sqs.list_queues()
        sqs.list_queues()
    assert [c.attempt for c in kit.calls] == [1, 2, 1]
    assert kit.calls[0].waited == 0 and 0 <= kit.calls[1].waited <= 1 and kit.calls[2].waited == 0


def test_an_error_that_is_not_retried_has_one_attempt():
    kit = kit_with({"error": {"code": "AccessDenied", "message": "no", "status": 403}})
    with kit, pytest.raises(ClientError):
        client("sqs", "standard", 5).list_queues()
    assert [(c.attempt, c.waited) for c in kit.calls] == [(1, 0.0)]
