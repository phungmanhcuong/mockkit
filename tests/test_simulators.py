"""`simulators=[...]`: a service simulator that replays recordings of AWS answers instead of moto, under the same stubs,
permissions, limits and weather. How equal they are to AWS is compared in conformance/ (mode `simulators`)."""

import asyncio
import io
import json
import sys
import time
from datetime import datetime, timezone

import boto3
import pytest
from aiobotocore.session import get_session
from botocore.exceptions import ClientError

from mockkit import Kit, MockError
from mockkit.story import Story

ALL = ["dynamodb", "s3", "sqs"]


def kit_of(*services, **options):
    return Kit(simulators=services or ALL, settle=0, **options)


def test_the_three_services_keep_state_and_the_helpers_read_it():
    with kit_of() as kit:
        kit.table("orders", {"pk": "o-1", "n": 1})
        kit.bucket("files")
        boto3.client("s3").put_object(Bucket="files", Key="a.txt", Body="hello")
        url = kit.queue("jobs")
        table = boto3.resource("dynamodb").Table("orders")
        table.update_item(Key={"pk": "o-1"}, UpdateExpression="ADD n :one", ExpressionAttributeValues={":one": 1})
        boto3.client("s3").upload_fileobj(io.BytesIO(b"x" * 100_000), "files", "big.bin")
        assert boto3.client("s3").get_object(Bucket="files", Key="a.txt")["Body"].read() == b"hello"
        sqs = boto3.client("sqs")
        for n in (1, 2):
            sqs.send_message(QueueUrl=url, MessageBody=json.dumps({"n": n}))
        assert len(sqs.receive_message(QueueUrl=url)["Messages"]) == 1  # in flight, and still in the queue
        assert kit.items("orders") == [{"pk": "o-1", "n": 2}]
        assert len(kit.objects("files")["big.bin"]) == 100_000 and kit.objects("files")["a.txt"] == "hello"
        assert kit.messages("jobs") == [{"n": 1}, {"n": 2}]
    with kit_of() as kit:  # and every test starts empty
        assert boto3.client("sqs").list_queues().get("QueueUrls", []) == []


def test_a_stub_comes_first_and_the_call_list_names_who_answered():
    doc = {"aws": [{"service": "sqs", "operation": "GetQueueUrl", "response": {"QueueUrl": "https://stub"}}]}
    with kit_of("sqs") as kit:
        kit.load_doc(doc)
        kit.queue("jobs")
        sqs = boto3.client("sqs")
        assert sqs.get_queue_url(QueueName="any")["QueueUrl"] == "https://stub"
        sqs.list_queues()
        assert [c.stub for c in kit.calls][-1] == "simulator"


def test_a_bucket_name_aws_refuses_is_refused():
    with kit_of("s3") as kit, pytest.raises(ClientError, match="InvalidBucketName"):
        kit.bucket("b")  # moto takes it


def test_the_layers_above_moto_work_as_they_do_with_it():
    with kit_of("dynamodb") as kit:  # permissions
        kit.table("t", {"pk": "1"})
        with kit.as_role({"Statement": [{"Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": "*"}]}):
            table = boto3.resource("dynamodb").Table("t")
            assert table.get_item(Key={"pk": "1"})["Item"] == {"pk": "1"}
            with pytest.raises(ClientError, match="AccessDenied"):
                table.put_item(Item={"pk": "2"})
        assert kit.items("t") == [{"pk": "1"}]
    with kit_of("sqs") as kit:  # limits
        url = kit.queue("q")
        with pytest.raises(ClientError, match="between 1 and 10"):
            boto3.client("sqs").receive_message(QueueUrl=url, MaxNumberOfMessages=11)


def test_a_topic_delivers_to_a_queue_by_its_filter_policy():
    with kit_of("sns", "sqs") as kit:  # in this order too
        arn, _ = kit.topic("orders"), kit.queue("big")
        kit.subscription("orders", "big", filter_policy={"size": ["big"]}, raw=True)
        for size in ("small", "big"):
            boto3.client("sns").publish(
                TopicArn=arn, Message=size, MessageAttributes={"size": {"DataType": "String", "StringValue": size}}
            )
        assert kit.messages("big") == ["big"]


def test_visibility_and_ttl_follow_the_kits_clock():
    with kit_of("sqs", "s3") as kit:
        url = kit.queue("q", visibility_timeout=30)
        sqs = boto3.client("sqs")
        sqs.send_message(QueueUrl=url, MessageBody="m")
        assert len(sqs.receive_message(QueueUrl=url)["Messages"]) == 1
        assert "Messages" not in sqs.receive_message(QueueUrl=url)
        kit.clock.advance(seconds=31)
        again = sqs.receive_message(QueueUrl=url, AttributeNames=["All"])["Messages"][0]
        assert again["Attributes"]["ApproximateReceiveCount"] == "2"
    with kit_of("s3") as kit:
        kit.clock.set(datetime(2030, 1, 2, tzinfo=timezone.utc))
        kit.bucket("bbb")
        boto3.client("s3").put_object(Bucket="bbb", Key="k", Body="v")
        assert boto3.client("s3").head_object(Bucket="bbb", Key="k")["LastModified"].year == 2030


@pytest.mark.parametrize("run", range(3))
def test_a_conditional_write_has_one_winner(run):
    def claim(n):
        try:
            boto3.client("dynamodb").put_item(
                TableName="t", Item={"pk": {"S": "x"}}, ConditionExpression="attribute_not_exists(pk)"
            )
            return 1
        except ClientError as e:
            assert e.response["Error"]["Code"] == "ConditionalCheckFailedException"
            return 0

    with kit_of("dynamodb") as kit:
        kit.table("t")
        kit.meet("dynamodb.PutItem", 6)
        assert sum(kit.together(6, claim)) == 1


@pytest.mark.parametrize("answered_by", [{"moto": ["sqs", "dynamodb"]}, {"simulators": ["sqs", "dynamodb"]}])
def test_an_answer_has_the_members_aws_sends_and_no_more(answered_by):
    """AWS leaves `Failed` out if nothing failed (snapshot sqs.batch.max-entries); reading it is a KeyError."""
    with Kit(settle=0, **answered_by) as kit:
        url = kit.queue("q")
        sqs, db = boto3.client("sqs"), boto3.client("dynamodb")
        sent = sqs.send_message_batch(QueueUrl=url, Entries=[{"Id": "1", "MessageBody": "m"}])
        assert "Failed" not in sent and len(sent["Successful"]) == 1
        got = sqs.receive_message(QueueUrl=url)["Messages"][0]["ReceiptHandle"]
        gone = sqs.delete_message_batch(QueueUrl=url, Entries=[{"Id": "1", "ReceiptHandle": got}])
        assert gone.keys() == {"Successful", "ResponseMetadata"}
        kit.table("t")
        put = {"PutRequest": {"Item": {"pk": {"S": "1"}}}}
        assert db.batch_write_item(RequestItems={"t": [put]}).keys() == {"UnprocessedItems", "ResponseMetadata"}
        asked = db.batch_write_item(RequestItems={"t": [put]}, ReturnConsumedCapacity="TOTAL")
        assert asked["ConsumedCapacity"]


@pytest.mark.parametrize("answered_by", [{"moto": ["dynamodb"]}, {"simulators": ["dynamodb"]}])
def test_a_batch_names_each_key_of_a_table_once(answered_by):
    def put(pk, more):
        return {"PutRequest": {"Item": {"pk": {"S": pk}, "a": {"S": more}}}}

    gone = {"DeleteRequest": {"Key": {"pk": {"S": "1"}}}}
    with Kit(settle=0, **answered_by) as kit:
        kit.table("t"), kit.table("u")
        db = boto3.client("dynamodb")
        db.batch_write_item(RequestItems={"t": [gone], "u": [gone]})  # two tables: two items
        db.batch_write_item(RequestItems={"t": [put("1", "x"), put("2", "x")], "u": [put("1", "x")]})
        for twice in ([put("1", "x"), put("1", "y")], [put("1", "x"), gone]):
            with pytest.raises(ClientError, match="Provided list of item keys contains duplicates"):
                db.batch_write_item(RequestItems={"t": twice})
        assert len(kit.items("t")) == 2


@pytest.mark.parametrize("answered_by", [{"moto": ["dynamodb"]}, {"simulators": ["dynamodb"]}])
def test_a_transaction_reads_up_to_100_items(answered_by):
    with Kit(settle=0, **answered_by) as kit:
        kit.table("t", {"pk": "7"})
        gets = [{"Get": {"TableName": "t", "Key": {"pk": {"S": str(n)}}}} for n in range(101)]
        got = boto3.client("dynamodb").transact_get_items(TransactItems=gets[:100])["Responses"]
        assert len(got) == 100 and got[7]["Item"] == {"pk": {"S": "7"}}
        with pytest.raises(ClientError, match="less than or equal to 100"):
            boto3.client("dynamodb").transact_get_items(TransactItems=gets)


def test_an_expired_item_goes_when_the_test_says_so():
    with kit_of("dynamodb") as kit:
        kit.table("t", {"pk": "old", "until": int(time.time()) - 60}, {"pk": "new", "until": 9_999_999_999})
        boto3.client("dynamodb").update_time_to_live(
            TableName="t", TimeToLiveSpecification={"Enabled": True, "AttributeName": "until"}
        )
        kit.aws.simulators["dynamodb"].expire_items()
        assert [i["pk"] for i in kit.items("t")] == ["new"]


@pytest.mark.parametrize("answered_by", [{"moto": ["dynamodb"]}, {"simulators": ["dynamodb"]}])
def test_an_item_that_an_update_fills_to_the_limit_is_taken(answered_by):
    """409,600 bytes with the names (snapshot dynamodb.item.max-400kb); moto alone stops at 405,000."""
    with Kit(settle=0, **answered_by) as kit:
        kit.table("t", {"pk": "1", "a": "x" * 200_000})
        table = boto3.resource("dynamodb").Table("t")

        def fill(size):
            text = "x" * (size - 2 - 1 - 1 - 200_000 - 1)  # pk, "1", a, its text, b
            table.update_item(Key={"pk": "1"}, UpdateExpression="SET b = :b", ExpressionAttributeValues={":b": text})

        fill(409_600)
        with pytest.raises(ClientError, match="Item size .*has exceeded the maximum allowed size"):
            fill(409_601)


def test_an_async_client_gets_its_answers_and_a_body_it_can_await():
    async def go():
        async with get_session().create_client("s3", region_name="us-east-1") as s3:
            await s3.put_object(Bucket="files", Key="a", Body=b"hello")
            async with (await s3.get_object(Bucket="files", Key="a"))["Body"] as body:
                return await body.read()

    with kit_of("s3") as kit:
        kit.bucket("files")
        assert asyncio.run(go()) == b"hello"
        assert kit.objects("files") == {"a": "hello"}


def test_a_mock_file_declares_resources_for_the_simulators(tmp_path):
    doc = {
        "resources": {
            "tables": {"t": [{"pk": "1"}]},
            "queues": [{"name": "q", "dead_letter": "dead", "max_receive_count": 2}, "dead"],
            "buckets": {"bbb": {"a": "text"}},
        },
        "expect": {"queues": {"q": [{"id": "1"}]}, "tables": {"t": [{"pk": "1"}]}, "buckets": {"bbb": {"a": "text"}}},
    }
    (tmp_path / "m.json").write_text(json.dumps(doc))
    kit = kit_of()
    kit.load(tmp_path / "m.json")
    with kit:
        assert "moto" not in kit.aws.moto and kit.aws.simulators.keys() == {*ALL}
        url = boto3.client("sqs").get_queue_url(QueueName="q")["QueueUrl"]
        boto3.client("sqs").send_message(QueueUrl=url, MessageBody='{"id": "1"}')


def test_what_no_simulator_does_is_said_and_not_guessed(tmp_path):
    with kit_of("s3", "sqs") as kit:
        kit.bucket("bbb")
        with pytest.raises(MockError, match=r"GetBucketWebsite.*use moto=\['s3'\]"):
            boto3.client("s3").get_bucket_website(Bucket="bbb")
        with pytest.raises(MockError, match=r"a flow takes its messages from moto.*use moto=\['sqs'\]"):
            Story(kit, tmp_path, tmp_path).on("sqs:q", "a worker", lambda event, context: None)
        with pytest.raises(MockError, match="this needs moto for dynamodb"):
            kit.table("t")


@pytest.mark.parametrize(
    "options, text",
    [
        ({"simulators": "sqs"}, "takes a list of services"),
        ({"simulators": ["sqs"], "moto": ["sqs"]}, "one of the two holds a service's state"),
        ({"simulators": ["sqs"], "record": True}, "do not go with record mode"),
        ({"simulators": ["sqs"], "aws": False}, "do not go with record mode or aws=False"),
        ({"simulators": ["kinesis"]}, r"there are simulators for \['dynamodb', 's3', 'sns', 'sqs'\]; use moto"),
    ],
)
def test_options_that_make_no_sense_are_refused(options, text):
    with pytest.raises(MockError, match=text):
        with Kit(settle=0, **options):
            pass


def test_a_simulator_that_is_not_installed_is_named(monkeypatch):
    monkeypatch.setitem(sys.modules, "sqs_simulator", None)
    with pytest.raises(MockError, match=r"aws-sqs-simulator is not installed; install mockkit\[simulators\]"):
        with kit_of("sqs"):
            pass


def test_the_marker_and_the_ini_setting_choose_them(pytester):
    pytester.makepyfile(
        """
        import boto3, pytest

        def test_ini(mockkit):
            assert mockkit.simulators == ("sqs",) and mockkit.queue("q")

        @pytest.mark.mockkit(simulators=["dynamodb"])
        def test_marker(mockkit):
            assert mockkit.simulators == ("dynamodb",) and mockkit.table("t")
        """
    )
    pytester.makeini("[pytest]\nmockkit_simulators = sqs")
    pytester.runpytest().assert_outcomes(passed=2)
