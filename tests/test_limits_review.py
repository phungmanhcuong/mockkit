"""The limits layer after an independent review: values without a type, a topic named by TargetArn, entries that fail
alone with moto, the words of the ini option, nested mocks, and what docs/limits.md calls recorded."""

import json
import re
import sys
import warnings
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from limit_calls import MIB, Q, c, item, send_batch, sqs_entry

from mockkit import AwsMock, Kit, MockError, limits, moto_backend

ROOT = Path(__file__).resolve().parents[1]
pytest_plugins = ["pytester"]


def stub(service, operation, **more):
    return {"service": service, "operation": operation, "response": {}, "lenient": True, **more}


# --- a DynamoDB value with no type, or with two -----------------------------------------------------------------------


@pytest.mark.parametrize("value", [{}, {"S": "a", "N": "1"}, {"L": [{}]}, {"M": {"k": {}}}], ids=str)
def test_a_value_without_exactly_one_type_does_not_break_the_size_check(value):
    bad = {**item(1), "v": value}
    operations = ("PutItem", "BatchWriteItem", "TransactWriteItems", "UpdateItem")
    with AwsMock([stub("dynamodb", o) for o in operations]):
        ddb = c("dynamodb")
        ddb.put_item(TableName="t", Item=bad)
        ddb.batch_write_item(RequestItems={"t": [{"PutRequest": {"Item": bad}}]})
        ddb.transact_write_items(TransactItems=[{"Put": {"TableName": "t", "Item": bad}}])
        ddb.update_item(
            TableName="t", Key=item(1), UpdateExpression="SET v = :v", ExpressionAttributeValues={":v": value}
        )


def test_a_value_with_two_types_counts_both_and_an_empty_one_nothing():
    assert limits.item_size({"v": {}}) == 1
    assert limits.item_size({"v": {"S": "abc", "N": "1"}}) == 1 + 3 + 2


# --- a topic named by TargetArn ---------------------------------------------------------------------------------------


def test_a_topic_named_by_target_arn_has_its_own_limit_too():
    with Kit(moto=["sns"], settle=0):
        sns = c("sns")
        topic = sns.create_topic(Name="big", Attributes={"MaximumMessageSize": str(MIB)})["TopicArn"]
        sns.publish(TargetArn=topic, Message="x" * MIB)
        with pytest.raises(ClientError, match="Message too long"):
            sns.publish(TargetArn=topic, Message="x" * (MIB + 1))
        other = sns.create_topic(Name="plain")["TopicArn"]
        with pytest.raises(ClientError, match="Message too long"):
            sns.publish(TargetArn=other, Message="x" * 262145)


# --- entries that fail alone, with moto -------------------------------------------------------------------------------

MALFORMED = {"ErrorCode": "MalformedDetail", "ErrorMessage": "Detail is malformed."}


def event(detail):
    return {"Source": "s", "DetailType": "d", "Detail": detail}


def test_an_event_whose_detail_is_json_but_no_object_fails_in_moto_and_is_not_delivered():
    entries = [event("[1]"), event('{"n": 1}'), event('"text"'), event("1"), event("not json")]
    given = json.dumps(entries)
    with Kit(moto=["events", "sqs"], settle=0) as kit:
        url = c("sqs").create_queue(QueueName="q")["QueueUrl"]
        c("events").put_rule(Name="all", EventPattern=json.dumps({"source": ["s"]}))
        c("events").put_targets(Rule="all", Targets=[{"Id": "1", "Arn": "arn:aws:sqs:us-east-1:123456789012:q"}])
        got = c("events").put_events(Entries=entries)
        arrived = c("sqs").receive_message(QueueUrl=url, MaxNumberOfMessages=10).get("Messages", [])
        sent = next(k.request for k in kit.calls if k.target == "events.PutEvents")
    assert [e.get("ErrorCode") for e in got["Entries"]] == ["MalformedDetail", None] + ["MalformedDetail"] * 3
    assert got["Entries"][0] == MALFORMED and got["FailedEntryCount"] == 4
    assert [json.loads(m["Body"])["detail"] for m in arrived] == [{"n": 1}]
    assert json.dumps(entries) == given and sent["Entries"] == entries  # the caller's list and the call list keep it


def test_a_message_with_a_delay_out_of_range_fails_in_moto_with_its_own_value_and_is_not_queued():
    with Kit(moto=["sqs"], settle=0):
        c("sqs").create_queue(QueueName="q")
        got = send_batch([sqs_entry(1, DelaySeconds=-1), sqs_entry(2, DelaySeconds=0), sqs_entry(3, DelaySeconds=5000)])
        arrived = c("sqs").receive_message(QueueUrl=Q, MaxNumberOfMessages=10)["Messages"]
    assert [s["Id"] for s in got["Successful"]] == ["2"] and len(arrived) == 1
    assert [(f["Id"], f["SenderFault"], f["Message"].split(" for ")[0]) for f in got["Failed"]] == [
        ("1", True, "Value -1"),
        ("3", True, "Value 5000"),
    ]


@pytest.mark.parametrize("switch", [False, "warn"])
def test_with_the_limits_off_moto_gets_the_entries_as_they_are(switch):
    with Kit(moto=["events"], settle=0, limits=switch):
        with warnings.catch_warnings(record=True) as said:
            warnings.simplefilter("always")
            got = c("events").put_events(Entries=[event("[1]")])
    assert got["FailedEntryCount"] == 0
    texts = " ".join(str(w.message) for w in said)
    assert "EventDetail should be of type dict" in texts  # moto's own words
    assert ("Detail is malformed" in texts) == (switch == "warn")


# --- nested mocks -----------------------------------------------------------------------------------------------------

SEND = [stub("sqs", "SendMessage")]


def too_long():
    c("sqs").send_message(QueueUrl=Q, MessageBody="x" * (MIB + 1))


def test_the_innermost_mock_that_has_a_switch_decides():
    with AwsMock(SEND, limits=False):
        too_long()
        with AwsMock(SEND, limits=True), pytest.raises(ClientError, match="shorter than"):
            too_long()
        with AwsMock(SEND):  # says nothing: what is around it stays in force
            too_long()
        with AwsMock(SEND, limits="warn"), pytest.warns(UserWarning, match="mockkit limit"):
            too_long()
    with AwsMock(SEND, limits=True), AwsMock(SEND, limits=False):
        too_long()
    with AwsMock(SEND), pytest.raises(ClientError, match="shorter than"):  # nobody says anything: on
        too_long()


def test_nested_kits_and_a_mock_file_follow_the_same_rule():
    off, on = Kit(settle=0), Kit(settle=0)
    off.load_doc({"limits": False, "aws": SEND})
    on.load_doc({"limits": True, "aws": SEND})
    with off:
        too_long()
        with on, pytest.raises(ClientError):
            too_long()
        with Kit(settle=0):
            too_long()
        too_long()
    with on, off:
        too_long()


def test_none_is_no_value_for_a_mock_file():
    with pytest.raises(MockError, match="`limits` is true, false or"):
        Kit().load_doc({"limits": None})


def test_the_pages_of_a_list_follow_the_innermost_switch():
    for outer, inner, expected in ((False, True, 1000), (True, False, 1003)):
        with Kit(moto=["s3"], settle=0, limits=outer), AwsMock(limits=inner):
            s3 = c("s3")
            s3.create_bucket(Bucket="bucket")
            with moto_backend.setup():
                for n in range(1003):
                    s3.put_object(Bucket="bucket", Key=f"{n:04}", Body=b"")
            assert len(s3.list_objects_v2(Bucket="bucket", MaxKeys=2000)["Contents"]) == expected


# --- the words of the ini option --------------------------------------------------------------------------------------


@pytest.mark.parametrize("word, passes", [("0", True), ("off", True), ("No", True), ("1", False), ("on", False)])
def test_the_ini_option_takes_the_words_of_an_on_off_option(pytester, word, passes):
    pytester.makepyfile(
        """
        import boto3, pytest
        from mockkit import AwsMock

        @pytest.mark.mockkit
        def test_it(mockkit):
            mockkit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessageBatch", "response": {}}]})
            sqs = boto3.client("sqs", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
            sqs.send_message_batch(QueueUrl="q", Entries=[{"Id": str(i), "MessageBody": "x"} for i in range(11)])
        """
    )
    pytester.makeini(f"[pytest]\nmockkit_limits = {word}\n")
    out = pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider")
    out.assert_outcomes(**({"passed": 1} if passes else {"failed": 1}))


def test_pytests_own_toml_table_takes_false_in_quotes(pytester):
    if int(pytest.__version__.split(".")[0]) < 9:
        return  # [tool.pytest] is new in pytest 9
    pytester.makepyfile("def test_it(mockkit):\n    assert mockkit.aws.limits is False\n")
    pytester.makepyprojecttoml('[tool.pytest]\nmockkit_limits = "false"\n')
    pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)
    assert 'mockkit_limits = "false"' in (ROOT / "docs" / "limits.md").read_text()


# --- docs/limits.md ---------------------------------------------------------------------------------------------------


def snapshot_texts(value):
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in ([v] if k == "message" else snapshot_texts(v))]
    return []


def test_the_docs_say_as_recorded_only_for_a_text_the_snapshot_holds():
    sys.path.insert(0, str(ROOT / "tools"))
    import gen_docs

    recorded = 0
    for r in limits.table():
        if "error" not in r or not r["verified_on_aws"]:
            continue
        texts = snapshot_texts(json.loads((ROOT / r["verified_on_aws"]).read_text())["observed"])
        parts = re.split(r"\{\w+\}", r["error"]["message"])
        holds = any(re.fullmatch(".+".join(map(re.escape, parts)), t) for t in texts)
        assert (gen_docs.wording(r) == "as recorded") == holds, r["error"]
        recorded += holds
    assert recorded == 13  # 15 rows have a snapshot; the two of PutEvents hold no text, or a cut one
