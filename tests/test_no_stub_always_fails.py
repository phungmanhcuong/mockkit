"""Roadmap 1.1 (design Q): a call with no stub fails the test at the end, even when the code under test swallowed
the error, and the message names the call."""

import boto3
import pytest

from mockkit import Kit, MockError

R = "us-east-1"


def ddb():
    return boto3.client("dynamodb", region_name=R)


def test_a_swallowed_no_stub_error_still_fails_the_test():
    kit = Kit(settle=0)
    with pytest.raises(MockError, match=r"no stub for dynamodb.GetItem"):
        with kit:
            try:
                ddb().get_item(TableName="t", Key={"pk": {"S": "x"}})
            except Exception:  # the code under test hides it
                pass


def test_a_swallowed_no_stub_error_fails_even_with_strict_off():
    kit = Kit(settle=0, strict=False)
    with pytest.raises(MockError, match=r"no stub for dynamodb.GetItem"):
        with kit:
            try:
                ddb().get_item(TableName="t", Key={"pk": {"S": "x"}})
            except Exception:
                pass


def test_a_test_that_expects_the_missing_stub_error_can_say_so():
    kit = Kit(settle=0)
    with kit:
        with kit.expect_no_stub():
            with pytest.raises(MockError, match="no stub for dynamodb.GetItem"):
                ddb().get_item(TableName="t", Key={"pk": {"S": "x"}})


def test_expecting_a_missing_stub_that_never_happens_fails():
    kit = Kit(settle=0)
    with pytest.raises(MockError, match="expected a call with no stub"):
        with kit:
            with kit.expect_no_stub():
                pass


def test_a_call_that_has_a_stub_is_not_affected():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [{"service": "dynamodb", "operation": "GetItem", "response": {}}]})
    with kit:
        ddb().get_item(TableName="t", Key={"pk": {"S": "x"}})
