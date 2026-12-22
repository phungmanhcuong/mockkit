"""Roadmap 3.1 (design A): the limits layer. For every row of data/limits.json: a request exactly at the limit is
answered by the stub, one unit over gets the AWS error, in stub mode and, where moto holds the state, in moto mode."""

import json
from pathlib import Path

import boto3
import limit_calls
import pytest
from botocore.exceptions import ClientError

from mockkit import Kit, limits

R = "us-east-1"
Q = f"https://sqs.{R}.amazonaws.com/123456789012/q"
T = f"arn:aws:sns:{R}:123456789012:t"


def c(service):
    return boto3.client(service, region_name=R)


def entries(n):
    return [{"Id": str(i), "MessageBody": "x"} for i in range(n)]


# (service, operation, call(n) at the limit n=limit / over n=limit+1)
CALLS = {
    ("dynamodb", "BatchWriteItem"): (
        25,
        lambda n: c("dynamodb").batch_write_item(
            RequestItems={"t": [{"PutRequest": {"Item": {"pk": {"S": str(i)}}}} for i in range(n)]}
        ),
    ),
    ("dynamodb", "BatchGetItem"): (
        100,
        lambda n: c("dynamodb").batch_get_item(RequestItems={"t": {"Keys": [{"pk": {"S": str(i)}} for i in range(n)]}}),
    ),
    ("dynamodb", "TransactWriteItems"): (
        100,
        lambda n: c("dynamodb").transact_write_items(
            TransactItems=[{"Put": {"TableName": "t", "Item": {"pk": {"S": str(i)}}}} for i in range(n)]
        ),
    ),
    ("dynamodb", "TransactGetItems"): (
        100,
        lambda n: c("dynamodb").transact_get_items(
            TransactItems=[{"Get": {"TableName": "t", "Key": {"pk": {"S": str(i)}}}} for i in range(n)]
        ),
    ),
    ("sqs", "SendMessage#body"): (1048576, lambda n: c("sqs").send_message(QueueUrl=Q, MessageBody="x" * n)),
    ("sqs", "SendMessageBatch"): (10, lambda n: c("sqs").send_message_batch(QueueUrl=Q, Entries=entries(n))),
    ("sqs", "DeleteMessageBatch"): (
        10,
        lambda n: c("sqs").delete_message_batch(
            QueueUrl=Q, Entries=[{"Id": str(i), "ReceiptHandle": "h"} for i in range(n)]
        ),
    ),
    ("sqs", "ChangeMessageVisibilityBatch"): (
        10,
        lambda n: c("sqs").change_message_visibility_batch(
            QueueUrl=Q, Entries=[{"Id": str(i), "ReceiptHandle": "h", "VisibilityTimeout": 1} for i in range(n)]
        ),
    ),
    ("sqs", "ReceiveMessage#max"): (10, lambda n: c("sqs").receive_message(QueueUrl=Q, MaxNumberOfMessages=n)),
    ("sqs", "ReceiveMessage#wait"): (20, lambda n: c("sqs").receive_message(QueueUrl=Q, WaitTimeSeconds=n)),
    ("sqs", "SendMessage#delay"): (900, lambda n: c("sqs").send_message(QueueUrl=Q, MessageBody="x", DelaySeconds=n)),
    ("sns", "Publish"): (262144, lambda n: c("sns").publish(TopicArn=T, Message="x" * n)),
    ("sns", "PublishBatch"): (
        10,
        lambda n: c("sns").publish_batch(
            TopicArn=T, PublishBatchRequestEntries=[{"Id": str(i), "Message": "x"} for i in range(n)]
        ),
    ),
    ("events", "PutEvents"): (
        10,
        lambda n: c("events").put_events(
            Entries=[{"Source": "s", "DetailType": "d", "Detail": "{}"} for _ in range(n)]
        ),
    ),
}

CALLS.update(limit_calls.CALLS)


def stub_for(service, op):
    return {"service": service, "operation": op, "response": {}, "lenient": True, "times": 3}


def test_the_table_has_a_call_for_every_row():
    seen = {(r["service"], r["operation"]) for rows in limits.rows().values() for r in rows}
    assert seen == {(s, o.split("#")[0]) for s, o in CALLS}
    assert sum(len(v) for v in limits.rows().values()) == len(CALLS)


@pytest.mark.parametrize("key", sorted(CALLS))
def test_at_the_limit_the_stub_answers_and_one_over_gets_the_aws_error(key):
    service, op = key[0], key[1].split("#")[0]
    limit, call = CALLS[key]
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": [stub_for(service, op)]})
    with kit:
        call(limit)
        with pytest.raises(ClientError) as e:
            call(limit + 1)
    row = next(r for r in limits.rows()[(service, op)] if r["max"] == limit)
    assert e.value.response["Error"]["Code"] == row["error"]["code"]
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == row["error"]["status"]
    assert "mockkit" not in e.value.response["Error"]["Message"]  # AWS's own text, which code may compare
    assert "mockkit limit" in e.value.response["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-limit"]


def test_limits_can_be_switched_off():
    kit = Kit(settle=0, strict=False, limits=False)
    kit.load_doc({"aws": [stub_for("sqs", "SendMessageBatch")]})
    with kit:
        c("sqs").send_message_batch(QueueUrl=Q, Entries=entries(11))


def test_a_request_over_the_limit_is_refused_before_moto_answers():
    with Kit(moto=["dynamodb"], settle=0) as _:
        ddb = c("dynamodb")
        ddb.create_table(
            TableName="t",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        )
        with pytest.raises(ClientError, match="less than or equal to 25"):
            CALLS[("dynamodb", "BatchWriteItem")][1](26)


def test_every_row_names_its_source_date_and_error_and_verified_rows_point_at_a_snapshot():
    root = Path(__file__).resolve().parents[1]
    for rows in limits.rows().values():
        for r in rows:
            assert r["source"].startswith("https://docs.aws.amazon.com/") and r["checked"] and r["error"]["code"]
            if r["verified_on_aws"]:
                snap = json.loads((root / r["verified_on_aws"]).read_text())
                assert snap["header"]["date"], r


# --- the checker itself: exact answers, edges and shapes (written to kill mutants, roadmap 3.3) ---------------------


def over(service, op, request):
    return limits.check(service, op, request)


def test_check_returns_none_at_the_limit_and_the_error_one_over_with_the_row():
    assert over("sqs", "SendMessageBatch", {"Entries": [{}] * 10}) is None
    got = over("sqs", "SendMessageBatch", {"Entries": [{}] * 11})
    assert (got["code"], got["status"]) == ("AWS.SimpleQueueService.TooManyEntriesInBatchRequest", 400)
    assert got["message"] == "Maximum number of entries per request are 10. You have sent 11."
    assert got["hint"].startswith("mockkit limit: 10 entries; this request has 11 (https://docs.aws.amazon.com/")
    assert got["rule"]["max"] == 10 and got["rule"]["path"] == "Entries"


def test_the_map_key_goes_into_the_message_of_a_dynamodb_row():
    got = over("dynamodb", "BatchWriteItem", {"RequestItems": {"orders": [{}] * 26}})
    assert got["message"].startswith("1 validation error detected: Value at 'RequestItems.orders.member' failed")
    got = over("dynamodb", "BatchGetItem", {"RequestItems": {"orders": {"Keys": [{}] * 101}}})
    assert "RequestItems.orders.member.Keys" in got["message"]


def test_each_table_in_a_batch_is_checked_alone_and_then_all_tables_together():
    ok = {"RequestItems": {"a": [{}] * 12, "b": [{}] * 13}}
    assert over("dynamodb", "BatchWriteItem", ok) is None
    bad = over("dynamodb", "BatchWriteItem", {"RequestItems": {"a": [{}] * 13, "b": [{}] * 13}})
    assert bad["message"] == "Too many items requested for the BatchWriteItem call"
    bad = over("dynamodb", "BatchWriteItem", {"RequestItems": {"a": [{}] * 25, "b": [{}] * 26}})
    assert "RequestItems.b.member" in bad["message"]


def test_bytes_are_counted_in_utf8_not_characters():
    two_bytes = "é"  # 2 bytes
    assert over("sns", "Publish", {"Message": two_bytes * 131072}) is None  # 262,144 bytes
    assert over("sns", "Publish", {"Message": two_bytes * 131072 + "x"}) is not None
    assert over("sns", "Publish", {"Message": "x" * 262144}) is None and over(
        "sns", "Publish", {"Message": "x" * 262145}
    )


def test_a_range_has_both_ends_and_names_the_value():
    assert over("sqs", "ReceiveMessage", {"MaxNumberOfMessages": 1}) is None
    low = over("sqs", "ReceiveMessage", {"MaxNumberOfMessages": 0})
    assert low["message"].startswith("Value 0 for parameter MaxNumberOfMessages is invalid.")
    assert over("sqs", "ReceiveMessage", {"MaxNumberOfMessages": 11})["message"].startswith("Value 11 for parameter")
    assert over("sqs", "ReceiveMessage", {"WaitTimeSeconds": 0}) is None
    assert over("sqs", "ReceiveMessage", {"WaitTimeSeconds": -1}) is not None
    assert over("sqs", "SendMessage", {"MessageBody": "x", "DelaySeconds": 0}) is None
    assert over("sqs", "SendMessage", {"MessageBody": "x", "DelaySeconds": -1}) is not None


def test_a_value_of_the_wrong_kind_or_a_missing_path_is_not_a_violation():
    assert over("sqs", "ReceiveMessage", {"MaxNumberOfMessages": True}) is None  # a bool is not a number here
    assert over("sqs", "ReceiveMessage", {"MaxNumberOfMessages": "99"}) is None
    assert over("sqs", "SendMessage", {"MessageBody": 5}) is None
    assert over("sqs", "SendMessageBatch", {"Entries": "x" * 99}) is None
    assert over("sqs", "SendMessageBatch", {}) is None
    assert over("dynamodb", "BatchWriteItem", {"RequestItems": [1] * 99}) is None  # `*` walks a map only
    assert over("s3", "GetObject", {"Bucket": "b"}) is None  # no row for this call
    assert over("sqs", "SendMessageBatch", None or {"Other": [{}] * 99}) is None


def test_bytes_values_count_by_length():
    assert over("sqs", "SendMessage", {"MessageBody": b"x" * 1048576}) is None
    assert over("sqs", "SendMessage", {"MessageBody": b"x" * 1048577}) is not None
    assert over("sqs", "SendMessage", {"MessageBody": bytearray(b"x") * 1048577}) is not None


def test_a_map_counts_by_its_keys():
    assert over("sqs", "SendMessageBatch", {"Entries": {str(i): 1 for i in range(11)}}) is not None


def test_one_row_per_operation_can_hold_two_paths():
    got = over("sqs", "ReceiveMessage", {"MaxNumberOfMessages": 10, "WaitTimeSeconds": 21})
    assert got["message"].startswith("Value 21 for parameter WaitTimeSeconds")


def test_a_range_row_without_a_minimum_has_only_an_upper_bound(monkeypatch):
    row = {
        "service": "x",
        "operation": "Y",
        "rule": "range",
        "path": "N",
        "max": 5,
        "error": {"code": "E", "status": 400, "message": "n {value}"},
        "source": "s",
    }
    monkeypatch.setattr(limits, "rows", lambda: {("x", "Y"): [row]})
    assert limits.check("x", "Y", {"N": -100}) is None
    assert limits.check("x", "Y", {"N": 5}) is None
    assert limits.check("x", "Y", {"N": 6})["message"] == "n 6"


def test_the_hint_ends_with_how_to_switch_off_and_a_node_without_a_map_key_has_an_empty_key():
    assert over("sqs", "SendMessageBatch", {"Entries": [{}] * 11})["hint"].endswith(
        '; switch off with "limits": false in the mock file, Kit(limits=False) or ini mockkit_limits'
    )
    assert list(limits._nodes({"a": 1}, ["a"])) == [("", 1)]
