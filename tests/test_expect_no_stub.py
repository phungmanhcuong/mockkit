"""Bug B9 (design Q): `kit.expect_no_stub()` expects calls of its own thread (and of one operation, when named). It is
not a stretch of time in which every call without a stub is forgiven."""

import threading

import boto3
import pytest

from mockkit import Kit, MockError

R = "us-east-1"
Q = "https://sqs.us-east-1.amazonaws.com/123456789012/q"


def read():
    try:
        boto3.client("dynamodb", region_name=R).list_tables()
    except MockError:
        pass


def send():
    try:
        boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="x")
    except MockError:
        pass


def in_thread(fn):
    t = threading.Thread(target=fn, name="worker")
    t.start()
    t.join()


def test_a_call_of_another_thread_is_not_forgiven():
    with pytest.raises(MockError) as e, Kit(settle=0) as kit, kit.expect_no_stub():
        read()
        in_thread(send)
    text = str(e.value)
    assert "no stub for sqs.SendMessage" in text and "in thread worker" in text and "dynamodb" not in text


def test_a_call_of_another_thread_does_not_satisfy_the_block():
    with pytest.raises(MockError) as e, Kit(settle=0) as kit, kit.expect_no_stub():
        in_thread(send)
    text = str(e.value)
    assert "expected a call with no stub" in text
    assert "sqs.SendMessage in thread worker" in text and "any_thread=True" in text


def test_any_thread_takes_calls_of_every_thread():
    with Kit(settle=0) as kit, kit.expect_no_stub(any_thread=True):
        in_thread(send)


def test_a_target_expects_only_that_operation():
    with Kit(settle=0) as kit, kit.expect_no_stub("sqs.SendMessage"):
        send()
    with pytest.raises(MockError) as e, Kit(settle=0) as kit, kit.expect_no_stub("sqs.SendMessage"):
        send()
        read()
    assert "no stub for dynamodb.ListTables" in str(e.value) and "SendMessage" not in str(e.value)
    with pytest.raises(MockError, match="expected a call with no stub to sqs.SendMessage") as e:
        with Kit(settle=0) as kit, kit.expect_no_stub("sqs.SendMessage"):
            read()
    assert "dynamodb.ListTables" in str(e.value)


@pytest.mark.parametrize("bad", ["sqs.SendMesage", "GET /users", "sqs"])
def test_the_target_must_be_an_aws_operation(bad):
    with Kit(settle=0) as kit, pytest.raises(MockError):
        kit.expect_no_stub(bad)


def test_a_call_in_an_inner_block_counts_for_the_outer_one_too():
    with Kit(settle=0) as kit, kit.expect_no_stub():
        with kit.expect_no_stub():
            read()


def test_nested_blocks_with_targets_each_need_their_call():
    with Kit(settle=0) as kit, kit.expect_no_stub("dynamodb.ListTables"):
        read()
        with kit.expect_no_stub("sqs.SendMessage"):
            send()
    with pytest.raises(MockError, match="to dynamodb.ListTables"):
        with Kit(settle=0) as kit, kit.expect_no_stub("dynamodb.ListTables"), kit.expect_no_stub("sqs.SendMessage"):
            send()


def test_calls_before_the_block_still_fail_the_test():
    with pytest.raises(MockError, match="no stub for sqs.SendMessage"), Kit(settle=0) as kit:
        send()
        with kit.expect_no_stub():
            read()
