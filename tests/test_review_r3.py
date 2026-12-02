"""Regressions for the round-3 review findings that reproduced or were accepted."""

import json

import boto3
import pytest

from mockkit import AwsMock, HttpMock, Kit, MockError
from mockkit.aws import scrub


def ddb():
    return boto3.client("dynamodb", region_name="ap-southeast-1")


def test_f6_operators_inside_plain_dynamodb_matches():
    stubs = [
        {
            "service": "dynamodb",
            "operation": "Query",
            "plain": True,
            "match": {"ExclusiveStartKey": {"$exists": False}, "ExpressionAttributeValues": {":v": {"$regex": "^ac"}}},
            "response": {"Items": [], "Count": 0, "ScannedCount": 0},
        }
    ]
    with AwsMock(stubs) as m:
        ddb().query(TableName="tbl", KeyConditionExpression="c = :v", ExpressionAttributeValues={":v": {"S": "acme"}})
        with pytest.raises(MockError, match="does not match \\$regex"):
            ddb().query(
                TableName="tbl", KeyConditionExpression="c = :v", ExpressionAttributeValues={":v": {"S": "zeta"}}
            )
    assert len(m.calls) == 2


def test_f5_auto_filled_idempotency_token_is_not_recorded(write):
    srv = HttpMock(
        [
            {
                "method": "POST",
                "path": "/",
                "json": {"ARN": "arn:aws:secretsmanager:ap-southeast-1:987654321098:secret:s", "Name": "s"},
            }
        ]
    )
    f = write("sm.json", {})
    with srv:
        sm = boto3.client("secretsmanager", region_name="ap-southeast-1", endpoint_url=srv.url)
        with Kit(f, record=True):
            sm.create_secret(Name="s", SecretString="hunter2")
    rec = json.loads(f.read_text())["aws"][0]
    assert "ClientRequestToken" not in rec["match"] and rec["match"]["SecretString"] == {"$exists": True}
    assert ":123456789012:" in rec["response"]["ARN"]
    with Kit(f):  # replays: the new UUID is not compared
        sm = boto3.client("secretsmanager", region_name="ap-southeast-1")
        assert sm.create_secret(Name="s", SecretString="hunter2")["Name"] == "s"


def test_f4_more_secrets_and_queue_urls():
    out = scrub(
        {
            "Parameter": {"Type": "SecureString", "Value": "pw"},
            "AccessKeyId": "AKIAABCDEFGHIJKLMNOP",
            "QueueUrl": "https://sqs.ap-southeast-1.amazonaws.com/987654321098/q",
            "TemporaryPassword": "x",
        }
    )
    assert out["Parameter"]["Value"] == "REDACTED" and out["TemporaryPassword"] == "REDACTED"
    assert "ABCDEFGHIJKLMNOP" not in out["AccessKeyId"] and "/123456789012/q" in out["QueueUrl"]


@pytest.mark.parametrize(
    "entry, needle",
    [
        ({"service": "s3", "operation": "DeleteBucket", "response": {"x": 1}}, "returns no body"),
        (
            {"service": "dynamodb", "operation": "DescribeTable", "response": {"Table": {"CreationDateTime": True}}},
            "Invalid type",
        ),
        ({"service": "dynamodb", "operation": "GetItem", "response": {"Item": {"b": {"B": "not base64!"}}}}, "base64"),
        ({"service": "dynamodb", "operation": "ListTables", "times": 0, "response": {}}, "positive integer"),
        ({"service": "dynamodb", "operation": "ListTables", "times": True, "response": {}}, "positive integer"),
    ],
)
def test_f9_f11_f12_bad_stubs_rejected(entry, needle):
    with pytest.raises((MockError, ValueError)) as e:
        AwsMock([entry])
    assert needle in str(e.value)


def test_f7_s3_head_errors_use_status_codes():
    s3 = boto3.client("s3", region_name="ap-southeast-1")
    with AwsMock([{"service": "s3", "operation": "HeadObject", "error": {"code": "404", "status": 404}}]):
        with pytest.raises(s3.exceptions.ClientError) as e:
            s3.head_object(Bucket="bkt", Key="k")
    assert e.value.response["Error"]["Code"] == "404"


def test_f8_response_file_and_inline_response_conflict(write):
    write("r.json", {"TableNames": []})
    with pytest.raises(MockError, match="both give the response"):
        Kit(
            write(
                "m.json",
                {
                    "aws": [
                        {"service": "dynamodb", "operation": "ListTables", "response_file": "r.json", "response": {}}
                    ]
                },
            )
        )
