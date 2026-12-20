"""Roadmap 3.1 (design A): the limits layer. For every row of data/limits.json: a request exactly at the limit is
answered by the stub, one unit over gets the AWS error, in stub mode and, where moto holds the state, in moto mode."""

import json
from pathlib import Path

import boto3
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
    assert "mockkit limit" in e.value.response["Error"]["Message"]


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
