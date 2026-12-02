import json
from datetime import datetime

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError, ParamValidationError

from mockkit import AwsMock, Kit, MockError

DOCS = "../examples/docs"


def ddb():
    return boto3.client("dynamodb", region_name="ap-southeast-1")


# -- load-time checks: a wrong stub fails before any call -----------------------------------------------------
@pytest.mark.parametrize(
    "entry, needle",
    [
        ({"service": "dynamodbb", "operation": "GetItem"}, "did you mean ['dynamodb'"),
        ({"service": "dynamodb", "operation": "GetItems"}, "did you mean ['GetItem'"),
        ({"service": "dynamodb", "operation": "GetItem", "match": {"TableNmae": "t"}}, "TableNmae"),
        (
            {"service": "dynamodb", "operation": "PutItem", "error": {"code": "ConditionalCheckFailed"}},
            "ConditionalCheckFailedException",
        ),
        ({"service": "dynamodb", "operation": "GetItem", "response": {"Itme": {}}}, "Unknown parameter"),
        ({"service": "dynamodb", "operation": "GetItem", "response": {"Item": {"pk": "x"}}}, "Invalid type"),
        ({"service": "dynamodb", "operation": "GetItem", "respone": {}}, "unknown key(s) ['respone']"),
        ({"service": "dynamodb"}, "needs ('service', 'operation')"),
    ],
)
def test_bad_stub_is_rejected_at_load(entry, needle):
    with pytest.raises(MockError) as e:
        AwsMock([entry])
    assert needle in str(e.value)


def test_plain_items_typed_items_and_resource_layer():
    stubs = [
        {
            "service": "dynamodb",
            "operation": "GetItem",
            "plain": True,
            "match": {"Key": {"pk": "a"}},
            "response": {"Item": {"pk": "a", "n": 1.5, "tags": ["x"]}},
        },
        {
            "service": "dynamodb",
            "operation": "GetItem",
            "match": {"Key": {"pk": {"S": "b"}}},
            "response": {"Item": {"pk": {"S": "b"}}},
        },
    ]
    with AwsMock(stubs) as m:
        assert ddb().get_item(TableName="t", Key={"pk": {"S": "a"}})["Item"]["n"] == {"N": "1.5"}
        table = boto3.resource("dynamodb", region_name="ap-southeast-1").Table("t")
        assert table.get_item(Key={"pk": "b"})["Item"] == {"pk": "b"}
    assert m.unused() == []


def test_request_still_validated_by_botocore():
    with AwsMock([{"service": "dynamodb", "operation": "GetItem", "response": {}}]):
        with pytest.raises(ParamValidationError):
            ddb().get_item(TableName="t")  # Key missing


def test_unmatched_call_explains_the_first_difference():
    stubs = [
        {"service": "dynamodb", "operation": "GetItem", "match": {"TableName": "orders"}, "response": {}},
        {"service": "lambda", "operation": "Invoke", "response": {"StatusCode": 200}},
    ]
    with AwsMock(stubs), pytest.raises(MockError) as e:
        ddb().get_item(TableName="users", Key={"pk": {"S": "1"}})
    msg = str(e.value)
    assert "match.TableName: stub wants 'orders', request has 'users'" in msg
    assert "other stubs: lambda.Invoke" in msg


def test_times_gives_a_sequence_then_reports_used_up():
    stubs = [
        {
            "service": "dynamodb",
            "operation": "PutItem",
            "times": 1,
            "error": {"code": "ProvisionedThroughputExceededException", "message": "slow down"},
        },
        {"service": "dynamodb", "operation": "PutItem", "times": 1, "response": {}},
    ]
    with AwsMock(stubs):
        # retries off; otherwise botocore retries the throttle, as it does against AWS (test_learned.py)
        c = boto3.client("dynamodb", region_name="ap-southeast-1", config=Config(retries={"total_max_attempts": 1}))
        with pytest.raises(c.exceptions.ProvisionedThroughputExceededException):
            c.put_item(TableName="t", Item={"pk": {"S": "1"}})
        c.put_item(TableName="t", Item={"pk": {"S": "1"}})
        with pytest.raises(MockError, match="used up"):
            c.put_item(TableName="t", Item={"pk": {"S": "1"}})


def test_conditional_check_failed_carries_old_item():
    stub = {
        "service": "dynamodb",
        "operation": "PutItem",
        "plain": True,
        "error": {
            "code": "ConditionalCheckFailedException",
            "message": "The conditional request failed",
            "extra": {"Item": {"pk": "a", "version": 3}},
        },
    }
    with AwsMock([stub]), pytest.raises(ClientError) as e:
        ddb().put_item(TableName="t", Item={"pk": {"S": "a"}}, ReturnValuesOnConditionCheckFailure="ALL_OLD")
    assert e.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
    assert e.value.response["Item"] == {"pk": {"S": "a"}, "version": {"N": "3"}}
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400


def test_timestamps_and_blobs_become_python_types():
    stubs = [
        {
            "service": "dynamodb",
            "operation": "DescribeTable",
            "response": {"Table": {"TableName": "tbl", "CreationDateTime": "2026-12-02T10:00:00Z"}},
        },
        {"service": "dynamodb", "operation": "GetItem", "response": {"Item": {"b": {"B": "aGk="}}}},
    ]
    with AwsMock(stubs):
        assert isinstance(ddb().describe_table(TableName="t")["Table"]["CreationDateTime"], datetime)
        assert ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})["Item"]["b"]["B"] == b"hi"


def test_lambda_invoke_payload_function_error_and_async():
    stubs = [
        {
            "service": "lambda",
            "operation": "Invoke",
            "match": {"InvocationType": "Event"},
            "response": {"StatusCode": 202, "Payload": ""},
        },
        {
            "service": "lambda",
            "operation": "Invoke",
            "match": {"FunctionName": "bad"},
            "response": {"StatusCode": 200, "FunctionError": "Unhandled", "Payload": {"errorMessage": "boom"}},
        },
        {"service": "lambda", "operation": "Invoke", "response": {"StatusCode": 200, "Payload": "plain text"}},
    ]
    lam = boto3.client("lambda", region_name="ap-southeast-1")
    with AwsMock(stubs):
        r = lam.invoke(FunctionName="f", InvocationType="Event")
        assert (r["StatusCode"], r["Payload"].read()) == (202, b"")
        r = lam.invoke(FunctionName="bad")
        assert r["FunctionError"] == "Unhandled" and json.loads(r["Payload"].read()) == {"errorMessage": "boom"}
        assert lam.invoke(FunctionName="f")["Payload"].read() == b"plain text"


def test_clients_created_before_the_mock_are_covered():
    c = ddb()
    with AwsMock([{"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["tbl"]}}]):
        assert c.list_tables()["TableNames"] == ["tbl"]


def test_textract_sync_from_document(write):
    f = write(
        "m.json", {"aws": [{"service": "textract", "operation": "DetectDocumentText", "from_document": "invoice.docx"}]}
    )
    (f.parent / "invoice.docx").write_bytes(
        (__import__("pathlib").Path(__file__).parent / DOCS / "invoice.docx").resolve().read_bytes()
    )
    tx = boto3.client("textract", region_name="ap-southeast-1")
    with Kit(f):
        r = tx.detect_document_text(Document={"Bytes": b"x"})
    assert {b["BlockType"] for b in r["Blocks"]} == {"PAGE", "LINE", "WORD"}
    assert "Page" not in r["Blocks"][0]  # sync responses have no Page field


def test_textract_async_pages_follow_next_token(tmp_path):
    from pathlib import Path

    doc = (Path(__file__).parent / DOCS / "invoice.docx").resolve()
    stubs = [
        {"service": "textract", "operation": "StartDocumentAnalysis", "response": {"JobId": "job-1"}},
        {
            "service": "textract",
            "operation": "GetDocumentAnalysis",
            "match": {"JobId": "job-1"},
            "from_document": str(doc),
            "features": ["TABLES"],
        },
    ]
    tx = boto3.client("textract", region_name="ap-southeast-1")
    with AwsMock(stubs):
        job = tx.start_document_analysis(
            DocumentLocation={"S3Object": {"Bucket": "bkt", "Name": "k"}}, FeatureTypes=["TABLES"]
        )["JobId"]
        blocks, token, pages = [], None, 0
        while True:
            kw = {"NextToken": token} if token else {}
            r = tx.get_document_analysis(JobId=job, MaxResults=100, **kw)
            blocks += r["Blocks"]
            pages += 1
            token = r.get("NextToken")
            if not token:
                break
        with pytest.raises(MockError, match="was not issued"):
            tx.get_document_analysis(JobId=job, NextToken="forged")
    assert pages > 1 and r["JobStatus"] == "SUCCEEDED"
    assert all(b["Page"] == 1 for b in blocks)


def test_from_document_rejects_other_operations():
    with AwsMock([{"service": "textract", "operation": "AnalyzeExpense", "from_document": "x.pdf"}]):
        with pytest.raises(MockError, match="not AnalyzeExpense"):
            boto3.client("textract", region_name="ap-southeast-1").analyze_expense(Document={"Bytes": b"x"})


def test_record_mode_against_a_fake_endpoint_then_replay(write):
    """Record from a real wire endpoint (here a stub HTTP server speaking DynamoDB JSON), then replay offline."""
    from mockkit import HttpMock

    srv = HttpMock(
        [
            {
                "method": "POST",
                "path": "/",
                "match": {"headers": {"X-Amz-Target": "DynamoDB_20120810.GetItem"}},
                "json": {"Item": {"pk": {"S": "a"}, "owner": {"S": "arn:aws:iam::987654321098:root"}}},
            },
            {
                "method": "POST",
                "path": "/",
                "status": 400,
                "json": {
                    "__type": "com.amazonaws.dynamodb.v20120810#ConditionalCheckFailedException",
                    "message": "The conditional request failed",
                },
            },
        ]
    )
    f = write("rec.json", {"http": []})
    with srv:
        c = boto3.client("dynamodb", region_name="ap-southeast-1", endpoint_url=srv.url)
        with Kit(f, record=True):
            assert c.get_item(TableName="t", Key={"pk": {"S": "a"}})["Item"]["pk"] == {"S": "a"}
            with pytest.raises(c.exceptions.ConditionalCheckFailedException):
                c.put_item(TableName="t", Item={"pk": {"S": "a"}}, ConditionExpression="attribute_not_exists(pk)")
    saved = json.loads(f.read_text())
    assert [e["operation"] for e in saved["aws"]] == ["GetItem", "PutItem"]
    assert saved["aws"][1]["error"]["code"] == "ConditionalCheckFailedException"
    assert "987654321098" not in f.read_text() and "123456789012" in f.read_text()
    c = ddb()
    with Kit(f):  # replay: no server running now
        assert c.get_item(TableName="t", Key={"pk": {"S": "a"}})["Item"]["pk"] == {"S": "a"}
        with pytest.raises(c.exceptions.ConditionalCheckFailedException):
            c.put_item(TableName="t", Item={"pk": {"S": "a"}}, ConditionExpression="attribute_not_exists(pk)")


def test_record_mode_streams_lambda_payload(write):
    from mockkit import HttpMock

    srv = HttpMock(
        [
            {
                "method": "POST",
                "path": "/2015-03-31/functions/f/invocations",
                "json": {"ok": True},
                "headers": {"X-Amz-Executed-Version": "$LATEST"},
            }
        ]
    )
    f = write("lam.json", {})
    with srv:
        lam = boto3.client("lambda", region_name="ap-southeast-1", endpoint_url=srv.url)
        with Kit(f, record=True):
            assert json.loads(lam.invoke(FunctionName="f")["Payload"].read()) == {"ok": True}
    rec = json.loads(f.read_text())["aws"][0]
    assert rec["response"]["Payload"] == {"ok": True} and rec["response"]["StatusCode"] == 200
