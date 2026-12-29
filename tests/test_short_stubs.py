"""0.11: a stub in one line of Python, `mockkit.stub(target, match, response)`, with the checks of a mock file."""

from decimal import Decimal

import boto3
import pytest
import requests
from botocore.exceptions import ClientError

from mockkit import Kit, MockError

R = "us-east-1"
Q = "https://sqs.us-east-1.amazonaws.com/123456789012/q"


def table():
    return boto3.resource("dynamodb", region_name=R).Table("stock")


def test_a_dynamodb_read_in_plain_values():
    with Kit() as kit:
        kit.stub("dynamodb.GetItem", {"Key": {"pk": "SKU#kettle"}}, {"Item": {"qty": 12, "tags": {"a", "b"}}})
        assert table().get_item(Key={"pk": "SKU#kettle"})["Item"] == {"qty": Decimal(12), "tags": {"a", "b"}}
        with kit.expect_no_stub(), pytest.raises(MockError, match="stub wants 'SKU#kettle', request has 'SKU#pan'"):
            table().get_item(Key={"pk": "SKU#pan"})


def test_typed_values_with_plain_false():
    with Kit() as kit:
        key = {"pk": {"S": "a"}}
        kit.stub("dynamodb.GetItem", {"Key": key}, {"Item": {"qty": {"N": "3"}}}, plain=False)
        got = boto3.client("dynamodb", region_name=R).get_item(TableName="t", Key=key)
        assert got["Item"] == {"qty": {"N": "3"}}


@pytest.mark.parametrize(
    ("match", "response"),
    [
        ({"Key": {"pk": {"S": "a"}}}, {}),
        ({}, {"Item": {"qty": {"N": "3"}}}),
        ({}, {"Item": {"m": {"deep": [{"BOOL": True}]}}}),
    ],
)
def test_typed_values_are_not_guessed(match, response):
    """Taken as plain they would be a map with the key "S": the stub would never match, and nothing would say why."""
    with pytest.raises(MockError, match=r"write plain values.*or pass plain=False"):
        Kit().stub("dynamodb.GetItem", match, response)


def test_a_plain_map_that_only_looks_a_little_like_a_type_is_fine():
    with Kit() as kit:
        kit.stub("dynamodb.GetItem", {}, {"Item": {"sizes": {"S": 3, "M": 4}, "one": {"N": 5}, "x": {"L": "long"}}})
        assert table().get_item(Key={"pk": "a"})["Item"]["sizes"] == {"S": 3, "M": 4}


def test_an_aws_error_by_its_code_and_whole():
    with Kit() as kit:
        kit.stub("dynamodb.PutItem", error="ConditionalCheckFailedException", times=1)
        kit.stub(
            "dynamodb.PutItem", error={"code": "ThrottlingException", "message": "slow", "status": 400}, name="slow"
        )
        client = boto3.client("dynamodb", region_name=R)
        with pytest.raises(client.exceptions.ConditionalCheckFailedException):
            client.put_item(TableName="t", Item={"pk": {"S": "a"}})
        with pytest.raises(ClientError, match="slow"):
            client.put_item(TableName="t", Item={"pk": {"S": "a"}})
        assert kit.calls[-1].stub == "slow"


def test_http_answers(tmp_path):
    (tmp_path / "a.pdf").write_bytes(b"%PDF\xff")
    with Kit(base=tmp_path) as kit:
        kit.stub("POST /v1/refunds", {"json": {"amount": 3000}}, {"id": "r-1"}, status=201, headers={"X-Id": "7"})
        kit.stub("GET /v1/refunds/{id}", None, [1, 2])
        kit.stub("get /health", response="up")
        kit.stub("GET /raw", response=b"\x00\xff")
        kit.stub("GET /label", response={"$file": "a.pdf"})
        kit.stub("DELETE /v1/refunds/r-1", status=204)
        got = requests.post(kit.url + "/v1/refunds", json={"amount": 3000}, timeout=5)
        assert (got.status_code, got.json(), got.headers["X-Id"]) == (201, {"id": "r-1"}, "7")
        assert requests.get(kit.url + "/v1/refunds/r-1", timeout=5).json() == [1, 2]
        assert requests.get(kit.url + "/health", timeout=5).text == "up"
        assert requests.get(kit.url + "/raw", timeout=5).content == b"\x00\xff"
        assert requests.get(kit.url + "/label", timeout=5).content == b"%PDF\xff"
        assert requests.delete(kit.url + "/v1/refunds/r-1", timeout=5).status_code == 204


def test_a_broken_connection():
    with Kit() as kit:
        kit.stub("GET /x", error="connection_reset")
        with pytest.raises(requests.ConnectionError):
            requests.get(kit.url + "/x", timeout=5)


@pytest.mark.parametrize(
    ("args", "more", "said"),
    [
        (("dynamo.GetItem",), {}, "unknown AWS service 'dynamo'"),
        (("dynamodb.GetItems",), {}, "no operation 'GetItems'; did you mean"),
        (("dynamodb.GetItem", {"Kee": {}}), {}, r"match key\(s\) \['Kee'\] are not parameters"),
        (("dynamodb.GetItem", {}, {"Itm": {}}), {}, "Unknown parameter in response"),
        (("sqs.SendMessage", {"MessageBody": {"$regx": "x"}}), {}, "did you mean `\\$regex`"),
        (("sqs.SendMessage",), {"error": "NoSuchThing"}, "is not an error of sqs"),
        (("sqs.SendMessage", {}, {"MessageId": "1"}), {"error": "QueueDoesNotExist"}, "response or error, not both"),
        (("sqs.SendMessage",), {"status": 201}, "status= and headers= are for HTTP"),
        (("GET /x",), {"error": "NoSuchThing"}, "unknown fault 'NoSuchThing'"),
        (("GET /x", {}, {"a": 1}), {"error": "connection_reset"}, "response or error, not both"),
        (("SELECT 1",), {}, "a path starts with /"),
    ],
)
def test_it_is_checked_like_a_stub_in_a_file(args, more, said):
    with pytest.raises(MockError, match=said):
        Kit().stub(*args, **more)


def test_messages_name_the_line_that_made_the_stub():
    with pytest.raises(MockError, match=r"unused stub test_short_stubs\.py:\d+: stub sqs\.SendMessage"), Kit() as kit:
        kit.stub("sqs.SendMessage", {"MessageBody": "x"})
    with pytest.raises(MockError, match=r"unused stub test_short_stubs\.py:\d+: stub POST /x"), Kit() as kit:
        assert kit.url
        kit.stub("POST /x")


def test_times_name_and_lenient_work_as_in_a_file():
    with Kit() as kit:
        kit.stub("sqs.SendMessage", {"MessageBody": "a"}, {"MessageId": "1"}, times=1, name="first")
        kit.stub("sqs.SendMessage", {"MessageBody": "b"}, {"MessageId": "2"}, lenient=True)
        sqs = boto3.client("sqs", region_name=R)
        assert sqs.send_message(QueueUrl=Q, MessageBody="a")["MessageId"] == "1"
        kit.verify("sqs.SendMessage", stub="first")
        with kit.expect_no_stub(), pytest.raises(MockError, match=r"used up \(times=1\)"):
            sqs.send_message(QueueUrl=Q, MessageBody="a")


def test_the_stub_keeps_the_values_it_was_given():
    answer = {"MessageId": "1"}
    with Kit() as kit:
        kit.stub("sqs.SendMessage", {}, answer)
        answer["MessageId"] = "changed later"
        assert boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="a")["MessageId"] == "1"
