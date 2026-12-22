"""Roadmap 3.1 (design A), the whole table of data/limits.json with moto behind it, and what is around a refusal: the
switches, AWS's own error text, the hint in the test report, entries that fail alone, numbers AWS lowers."""

import json
import warnings
from pathlib import Path

import boto3
import limit_calls
import pytest
from botocore.exceptions import ClientError
from limit_calls import KB400, MIB, Q, T, c, item, send_batch, sqs_entry, transact
from test_limits import CALLS

from mockkit import AwsMock, Kit, MockError, limits, moto_backend

ROOT = Path(__file__).resolve().parents[1]
pytest_plugins = ["pytester"]


def rows_of(key):
    return limits.rows()[(key[0], key[1].split("#")[0])]


def one_over(call, limit):
    with pytest.raises(ClientError) as e:
        call(limit + 1)
    return e.value.response


def stub(service, operation, **more):
    return {"service": service, "operation": operation, "response": {}, "lenient": True, **more}


# --- the table with moto ----------------------------------------------------------------------------------------------

# at the limit moto answers these errors for reasons that have nothing to do with a limit of AWS
MOTO_DIFFERS = {
    ("dynamodb", "PutItem"): "ValidationException",  # known difference: moto refuses an item of exactly 400 KB
    ("dynamodb", "UpdateItem"): "ValidationException",
    ("dynamodb", "BatchWriteItem#item"): "ValidationException",
    ("kinesis", "PutRecords#bytes"): "InvalidArgumentException",  # moto has the older limit of 5 MB
    ("lambda", "Invoke#sync"): "ResourceNotFoundException",  # no function: moto needs Docker to run one
    ("lambda", "Invoke#event"): "ResourceNotFoundException",
    ("s3", "CompleteMultipartUpload"): "InvalidPart",  # the parts were never uploaded
    ("dynamodb", "TransactGetItems"): "ValidationException",  # moto has the older limit of 25
    ("sqs", "DeleteMessageBatch"): "AWS.SimpleQueueService.BatchEntryIdsNotDistinct",  # one handle for all entries
}
NOT_IN_MOTO = {("textract", "AnalyzeDocument"), ("textract", "AnalyzeExpense"), ("textract", "AnalyzeID")}


def resources():
    for name in ("t", "u"):
        c("dynamodb").create_table(
            TableName=name,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        )
    c("sqs").create_queue(QueueName="q")
    c("sqs").create_queue(QueueName="q.fifo", Attributes={"FifoQueue": "true"})
    c("sqs").send_message(QueueUrl=Q, MessageBody="waiting")  # a long poll returns at once
    c("sns").create_topic(Name="t")
    c("s3").create_bucket(Bucket="bucket")
    c("s3").put_object(Bucket="bucket", Key="k", Body=b"x")
    limit_calls.UPLOAD[0] = c("s3").create_multipart_upload(Bucket="bucket", Key="k")["UploadId"]
    c("kinesis").create_stream(StreamName="s", ShardCount=1)


SERVICES = ["dynamodb", "events", "kinesis", "lambda", "s3", "sns", "sqs", "textract"]


@pytest.mark.parametrize("key", sorted(set(CALLS) - NOT_IN_MOTO), ids="-".join)
def test_with_moto_a_call_at_the_limit_reaches_it_and_one_over_gets_the_aws_error(key):
    limit, call = CALLS[key]
    row = next(r for r in rows_of(key) if r["max"] == limit)
    with Kit(moto=SERVICES, settle=0):
        resources()
        got = None
        try:
            call(limit)
        except ClientError as e:
            got = e.response["Error"]["Code"]
            assert "x-mockkit-limit" not in e.response["ResponseMetadata"]["HTTPHeaders"]  # moto's own answer
        assert got == MOTO_DIFFERS.get(key)
        answer = one_over(call, limit)
    assert answer["Error"]["Code"] == row["error"]["code"]
    assert answer["ResponseMetadata"]["HTTPStatusCode"] == row["error"]["status"]
    assert "mockkit limit" in answer["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-limit"]


def test_rows_that_do_not_refuse_the_call_are_tested_below():
    assert set(limits.rows("entry")) | set(limits.rows("cap")) == limit_calls.OTHER
    assert {r.get("effect", "refuse") for r in limits.table()} == {"refuse", "entry", "cap"}


def test_a_row_says_what_aws_allows_and_where_its_error_text_is_from():
    for r in limits.table():
        assert r["says"] and r["source"].startswith("https://docs.aws.amazon.com/") and r["checked"], r
        if "error" in r:  # seen on AWS, seen somewhere else, or marked as general
            assert (
                r["verified_on_aws"]
                or r.get("message_source")
                or r["checked"] < "2026-12-22"
                or (r["message_verified"] is False)
            ), r


# --- around the table -------------------------------------------------------------------------------------------------


def test_a_payload_given_as_a_file_or_binary_counts_its_raw_bytes(tmp_path):
    f = tmp_path / "payload"
    f.write_bytes(b"\xff" * (6 * MIB + 1))
    with AwsMock([stub("lambda", "Invoke"), stub("dynamodb", "PutItem")]), open(f, "rb") as body:
        with pytest.raises(ClientError, match="RequestTooLargeException"):
            c("lambda").invoke(FunctionName="f", Payload=body)
        raw = {"pk": {"S": "001"}, "v": {"B": b"\xff" * (KB400 - 6)}}  # base64 would be a third longer
        c("dynamodb").put_item(TableName="t", Item=raw)


# --- a topic with its own limit ---------------------------------------------------------------------------------------


def test_a_topic_in_moto_can_raise_or_lower_its_message_size():
    entry = {"Id": "1", "Message": "x"}
    with Kit(moto=["sns"], settle=0):
        sns = c("sns")
        big = sns.create_topic(Name="big", Attributes={"MaximumMessageSize": str(MIB)})["TopicArn"]
        small = sns.create_topic(Name="small")["TopicArn"]
        sns.publish(TopicArn=big, Message="x" * MIB)
        sns.publish_batch(TopicArn=big, PublishBatchRequestEntries=[{**entry, "Message": "x" * MIB}])
        with pytest.raises(ClientError, match="InvalidParameter.*Message too long"):
            sns.publish(TopicArn=big, Message="x" * (MIB + 1))
        with pytest.raises(ClientError, match="BatchRequestTooLong"):
            sns.publish_batch(TopicArn=big, PublishBatchRequestEntries=[{**entry, "Message": "x" * (MIB + 1)}])
        sns.publish(TopicArn=small, Message="x" * 2048)
        sns.set_topic_attributes(TopicArn=small, AttributeName="MaximumMessageSize", AttributeValue="1024")
        with pytest.raises(ClientError) as e:
            sns.publish(TopicArn=small, Message="x" * 1025)
        assert "1024 bytes" in e.value.response["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-limit"]
        with pytest.raises(ClientError, match="NotFound"):  # no such topic: moto's answer, not a crash here
            sns.publish(TopicArn=T, Message="x")
    from moto.sns import models

    assert models.MAXIMUM_MESSAGE_LENGTH == 262144  # put back


# --- one entry fails, the call succeeds -------------------------------------------------------------------------------

LATE = "Value {} for parameter DelaySeconds is invalid. Reason: DelaySeconds must be >= 0 and <= 900."


def test_a_batch_entry_with_a_wrong_delay_fails_alone_in_the_answer_of_a_stub():
    ok = {"Successful": [{"Id": i, "MessageId": i, "MD5OfMessageBody": "m"} for i in "123"]}
    entries = [sqs_entry(1, DelaySeconds=901), sqs_entry(2, DelaySeconds=900), sqs_entry(3, DelaySeconds=-1)]
    with AwsMock([stub("sqs", "SendMessageBatch", response=ok)]):
        got = send_batch(entries)
        assert [s["Id"] for s in got["Successful"]] == ["2"]
        assert got["Failed"] == [
            {"Id": i, "SenderFault": True, "Code": "InvalidParameterValue", "Message": LATE.format(delay)}
            for i, delay in (("1", 901), ("3", -1))
        ]
        assert "Failed" not in send_batch(entries[1:2])
    error = {"code": "OverLimit", "message": "later"}
    with AwsMock([{"service": "sqs", "operation": "SendMessageBatch", "error": error}]):
        with pytest.raises(ClientError, match="OverLimit"):  # a stubbed error stays that error
            send_batch(entries)
    with AwsMock([stub("sqs", "SendMessageBatch", response=ok)], limits=False):
        assert "Failed" not in send_batch(entries)


def test_a_batch_entry_with_a_wrong_delay_fails_alone_with_moto():
    with Kit(moto=["sqs"], settle=0):
        c("sqs").create_queue(QueueName="q")
        got = send_batch([sqs_entry(1, DelaySeconds=901), sqs_entry(2, DelaySeconds=900)])
    assert [f["Id"] for f in got["Failed"]] == ["1"] and got["Failed"][0]["Code"] == "InvalidParameterValue"
    assert [s["Id"] for s in got["Successful"]] == ["2"]


MALFORMED = {"ErrorCode": "MalformedDetail", "ErrorMessage": "Detail is malformed."}


def test_an_event_whose_detail_is_no_json_object_fails_alone():
    def event(detail):
        return {"Source": "s", "DetailType": "d", "Detail": detail}

    entries = [event("not json"), event("{}"), event("[]"), {"Source": "s", "DetailType": "d"}]
    ids = [{"EventId": f"e-{i}"} for i in range(4)]
    success = stub("events", "PutEvents", response={"FailedEntryCount": 0, "Entries": ids})
    with AwsMock([success]):
        got = c("events").put_events(Entries=entries)
        assert got["Entries"] == [MALFORMED, ids[1], MALFORMED, ids[3]] and got["FailedEntryCount"] == 2
    with AwsMock([stub("events", "PutEvents")]):  # a stub that names no entries
        got = c("events").put_events(Entries=entries[1:3])
        assert got["Entries"] == [{}, MALFORMED] and got["FailedEntryCount"] == 1
    with Kit(moto=["events"], settle=0):
        got = c("events").put_events(Entries=entries[:2])
        assert got["Entries"][0] == MALFORMED and got["FailedEntryCount"] == 1


# --- numbers AWS lowers -----------------------------------------------------------------------------------------------


def test_a_list_call_returns_at_most_1000_whatever_it_asks_for():
    with Kit(moto=["s3"], settle=0) as kit:
        s3 = c("s3")
        with moto_backend.setup():
            s3.create_bucket(Bucket="bucket")
            for i in range(1005):
                s3.put_object(Bucket="bucket", Key=f"{i:04}", Body=b"")
        for operation, field in (
            ("list_objects_v2", "Contents"),
            ("list_objects", "Contents"),
            ("list_object_versions", "Versions"),
        ):
            got = getattr(s3, operation)(Bucket="bucket", MaxKeys=5000)
            assert (len(got[field]), got["IsTruncated"], got["MaxKeys"]) == (1000, True, 1000), operation
            assert kit.calls[-1].request["MaxKeys"] == 5000  # the call list shows what the code sent
        assert len(s3.list_objects_v2(Bucket="bucket", MaxKeys=7)["Contents"]) == 7
        pages = s3.get_paginator("list_objects_v2").paginate(Bucket="bucket", PaginationConfig={"PageSize": 5000})
        assert [len(p["Contents"]) for p in pages] == [1000, 5]


def test_list_parts_is_capped_too_and_the_switch_turns_it_off():
    with Kit(moto=["s3"], settle=0) as kit:
        s3 = c("s3")
        with moto_backend.setup():
            s3.create_bucket(Bucket="bucket")
            upload = s3.create_multipart_upload(Bucket="bucket", Key="k")["UploadId"]
            for n in range(1, 1004):
                s3.upload_part(Bucket="bucket", Key="k", UploadId=upload, PartNumber=n, Body=b"x")
        for switch, expected in ((True, 1000), ("warn", 1000), (False, 1003)):
            kit.aws.limits = switch
            got = s3.list_parts(Bucket="bucket", Key="k", UploadId=upload, MaxParts=2000)
            assert len(got["Parts"]) == expected


# --- the switches -----------------------------------------------------------------------------------------------------

ELEVEN = [sqs_entry(i) for i in range(11)]
DOC = {"aws": [stub("sqs", "SendMessageBatch")]}


def test_a_mock_file_switches_the_limits_off_for_its_test(tmp_path):
    (tmp_path / "off.json").write_text(json.dumps({**DOC, "limits": False}))
    (tmp_path / "on.json").write_text(json.dumps({**DOC, "limits": True}))
    (tmp_path / "none.json").write_text(json.dumps(DOC))
    with Kit("off.json", base=tmp_path, settle=0):
        send_batch(ELEVEN)
    with Kit("none.json", "off.json", base=tmp_path, settle=0):
        send_batch(ELEVEN)
    with Kit("on.json", "off.json", base=tmp_path, settle=0), pytest.raises(ClientError):
        send_batch(ELEVEN)  # the first file, the test's own, wins
    with Kit("on.json", base=tmp_path, settle=0, limits=False), pytest.raises(ClientError):
        send_batch(ELEVEN)  # a file wins over the Kit


def test_warn_answers_and_warns_with_the_limit():
    kit = Kit(settle=0, limits="warn")
    kit.load_doc(DOC)
    with kit, pytest.warns(UserWarning, match=r"sqs.SendMessageBatch: mockkit limit: 10 entries; this request has 11"):
        send_batch(ELEVEN)
    with AwsMock(DOC["aws"], limits="warn"), pytest.warns(UserWarning, match="entry 1: Value 901 for parameter"):
        assert "Failed" not in send_batch([sqs_entry(1, DelaySeconds=901)])
    with AwsMock(DOC["aws"], limits="warn"), warnings.catch_warnings():
        warnings.simplefilter("error")
        send_batch(ELEVEN[:10])


@pytest.mark.parametrize("value", ["off", "true", 1, None, "Warn"])
def test_another_value_of_the_switch_is_an_error(value):
    message = r'`limits` is true, false or "warn", got '
    with pytest.raises(MockError, match=message):
        Kit(limits=value)
    with pytest.raises(MockError, match="inline: " + message):
        Kit().load_doc({"limits": value})


def test_a_file_that_does_not_load_does_not_change_the_switch():
    kit = Kit()
    with pytest.raises(MockError):
        kit.load_doc({"limits": False, "expect": {"nothing": 1}})
    assert kit.aws.limits is True


INI = """
import boto3, pytest
from botocore.exceptions import ClientError

@pytest.mark.mockkit("m.json")
def test_it(mockkit):
    sqs = boto3.client("sqs", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    sqs.send_message_batch(QueueUrl="q", Entries=[{"Id": str(i), "MessageBody": "x"} for i in range(11)])
"""


@pytest.mark.parametrize(
    "ini, outcome, shown",
    [
        (
            None,
            {"failed": 1},
            "sqs.SendMessageBatch got AWS.SimpleQueueService.TooManyEntriesInBatchRequest from mockkit",
        ),
        ("true", {"failed": 1}, "TooManyEntriesInBatchRequest"),
        ("false", {"passed": 1}, ""),
        ("warn", {"passed": 1, "warnings": 1}, "mockkit limit: 10 entries"),
        ("of", {"errors": 1}, "ini mockkit_limits: `limits` is true, false or"),
    ],
)
def test_the_ini_option(pytester, ini, outcome, shown):
    pytester.makepyfile(INI)
    (pytester.path / "m.json").write_text(json.dumps(DOC))
    if ini:
        pytester.makeini(f"[pytest]\nmockkit_limits = {ini}\n")
    out = pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider")
    out.assert_outcomes(**outcome)
    assert shown in out.stdout.str()


def test_the_ini_option_reaches_tests_written_in_json(pytester):
    pytester.makepyfile(
        sender="""
import boto3
def send():
    sqs = boto3.client("sqs", region_name="us-east-1")
    sqs.send_message_batch(QueueUrl="q", Entries=[{"Id": str(i), "MessageBody": "x"} for i in range(11)])
    return "sent"
"""
    )
    (pytester.path / "m.json").write_text(json.dumps(DOC))
    cases = {"call": "sender:send", "cases": [{"name": "eleven", "input": {}, "output": "sent", "mocks": "m.json"}]}
    (pytester.path / "test_send.cases.json").write_text(json.dumps(cases))
    run = ("-q", "-p", "no:cacheprovider")
    pytester.runpytest_subprocess(*run).assert_outcomes(failed=1)
    pytester.makeini("[pytest]\nmockkit_limits = false\n")
    pytester.runpytest_subprocess(*run).assert_outcomes(passed=1)


# --- what the user is told --------------------------------------------------------------------------------------------


def swallow():
    try:
        send_batch(ELEVEN)
    except ClientError:
        pass


def test_an_unused_stub_names_the_refusal_the_code_swallowed():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessageBatch", "response": {}}]})
    with pytest.raises(MockError) as e, kit:
        swallow()
        swallow()
    lines = str(e.value).splitlines()
    assert lines[0] == "unused stub inline#aws[0]"
    assert lines[1].startswith(
        "sqs.SendMessageBatch got AWS.SimpleQueueService.TooManyEntriesInBatchRequest from mockkit: "
        "mockkit limit: 10 entries; this request has 11 (https://"
    )
    assert len(lines) == 2  # said once


def test_a_refusal_the_test_expects_does_not_fail_it():
    kit = Kit(settle=0)
    kit.load_doc(DOC)
    with kit:
        swallow()


def test_the_dynamodb_resource_is_checked_too():
    table = boto3.resource("dynamodb", region_name="us-east-1").Table("t")
    with AwsMock([stub("dynamodb", "PutItem")]), pytest.raises(ClientError, match="Item size has exceeded"):
        table.put_item(Item={"pk": "1", "v": "x" * KB400})


def test_a_transaction_of_two_puts_with_one_key_is_refused_by_moto():
    """The request alone does not say what the key is: with moto the table's key is known."""
    with Kit(moto=["dynamodb"], settle=0):
        resources_table()
        with pytest.raises(ClientError, match="cannot include multiple operations on one item"):
            transact([item(1), {**item(1), "v": {"S": "x"}}])


def resources_table():
    c("dynamodb").create_table(
        TableName="t",
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
    )


def test_the_docs_page_lists_every_limit():
    page = (ROOT / "docs" / "limits.md").read_text()
    assert page.count("\n| ") >= len(limits.table())
