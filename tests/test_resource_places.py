"""Design J: a declared table, queue or topic may live in another Region or account than the client."""

import os

import boto3
import pytest
from botocore.exceptions import ClientError

from mockkit import Kit, MockError

HOME, AWAY, OTHER, ME = "eu-west-1", "us-east-1", "111122223333", "123456789012"


@pytest.fixture(autouse=True)
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", AWAY)


def kit(resources, **doc):
    k = Kit(settle=0)
    k.load_doc({"resources": resources, **doc})
    return k


def code(call, **params):
    with pytest.raises(ClientError) as e:
        call(**params)
    return e.value.response["Error"]["Code"]


ORDERS = {"items": [{"pk": "o-1"}], "region": HOME}


def test_a_client_in_the_wrong_region_gets_not_found():
    key = {"pk": {"S": "o-1"}}
    resources = {
        "tables": {"orders": ORDERS, "here": [{"pk": "x"}]},
        "queues": [{"name": "jobs", "region": HOME}, "near"],
    }
    with kit(resources) as k:
        ddb = boto3.client("dynamodb")
        assert code(ddb.get_item, TableName="orders", Key=key) == "ResourceNotFoundException"
        assert "Item" in boto3.client("dynamodb", region_name=HOME).get_item(TableName="orders", Key=key)
        assert "Item" in ddb.get_item(TableName="here", Key={"pk": {"S": "x"}})  # no Region: the test's own
        url = k.scene.names["queue.jobs"]
        assert f"sqs.{HOME}." in url
        gone = "AWS.SimpleQueueService.NonExistentQueue"
        assert code(boto3.client("sqs").send_message, QueueUrl=url, MessageBody="x") == gone
        assert code(boto3.client("sqs").get_queue_url, QueueName="jobs") == gone
        boto3.client("sqs", region_name=HOME).send_message(QueueUrl=url, MessageBody="x")


def test_a_topic_in_another_region():
    with kit({"topics": [{"name": "news", "region": HOME}]}) as k:
        arn = k.scene.names["topic.news"]
        assert arn == f"arn:aws:sns:{HOME}:{ME}:news"
        assert code(boto3.client("sns").publish, TopicArn=arn, Message="x") == "NotFound"
        boto3.client("sns", region_name=HOME).publish(TopicArn=arn, Message="x")


def test_the_end_checks_look_where_the_resource_is():
    expect = {"tables": {"orders": [{"pk": "o-1"}]}, "queues": {"jobs": ["x"]}}
    resources = {
        "tables": {"orders": {**ORDERS, "account": OTHER}},
        "queues": [{"name": "jobs", "region": HOME, "account": OTHER}],
    }
    with kit(resources, expect=expect) as k:
        role = {"RoleArn": f"arn:aws:iam::{OTHER}:role/mover", "RoleSessionName": "mover"}
        k.moto = k.aws.moto = (*k.moto, "sts")
        given = boto3.client("sts").assume_role(**role)["Credentials"]
        keys = {"aws_access_key_id": given["AccessKeyId"], "aws_secret_access_key": given["SecretAccessKey"]}
        keys["aws_session_token"] = given["SessionToken"]
        sqs = boto3.client("sqs", region_name=HOME, **keys)
        sqs.send_message(QueueUrl=k.scene.names["queue.jobs"], MessageBody="x")
        assert boto3.client("dynamodb", region_name=HOME, **keys).describe_table(TableName="orders")["Table"]


def test_a_resource_of_another_account_is_not_found_by_name_and_refused_by_arn():
    resources = {
        "tables": {"orders": {"items": [], "account": OTHER}},
        "queues": [{"name": "jobs", "account": OTHER}],
        "topics": [{"name": "news", "account": OTHER}],
    }
    with kit(resources) as k:
        ddb, sqs, sns = (boto3.client(s) for s in ("dynamodb", "sqs", "sns"))
        assert code(ddb.describe_table, TableName="orders") == "ResourceNotFoundException"
        assert code(sqs.get_queue_url, QueueName="jobs") == "AWS.SimpleQueueService.NonExistentQueue"
        arn = f"arn:aws:dynamodb:{AWAY}:{OTHER}:table/orders"
        assert code(ddb.describe_table, TableName=arn) == "AccessDeniedException"
        url, topic = k.scene.names["queue.jobs"], k.scene.names["topic.news"]
        assert OTHER in url and topic == f"arn:aws:sns:{AWAY}:{OTHER}:news"
        assert code(sqs.send_message, QueueUrl=url, MessageBody="x") == "AccessDenied"
        assert code(sns.publish, TopicArn=topic, Message="x") == "AuthorizationError"
        with pytest.raises(ClientError, match="because no resource-based policy allows the SNS:Publish action"):
            sns.publish(TopicArn=topic, Message="x")


@pytest.mark.parametrize(
    "resources,says",
    [
        ({"tables": {"t": {"items": [], "region": "europe"}}}, "`region` must be a Region name"),
        ({"tables": {"t": {"items": [], "account": 111122223333}}}, "`account` must be 12 digits as text"),
        ({"queues": [{"name": "q", "regoin": HOME}]}, r"unknown key\(s\) \['regoin'\]; allowed .*'region'"),
        ({"topics": [{"name": "t", "regoin": HOME}]}, "an object has name, region, account"),
        ({"queues": [{"region": HOME}]}, "a queue needs a name"),
        ({"queues": [{"name": "q", "region": HOME}, "q"]}, "queue q is declared twice"),
        ({"topics": [{"name": 5}]}, "a queue or topic name must be text"),
    ],
)
def test_a_wrong_place_does_not_load(resources, says):
    with pytest.raises(MockError, match=says):
        kit(resources)


def test_the_account_does_not_stay_in_the_environment():
    with kit({"queues": [{"name": "q", "account": OTHER}]}):
        assert "MOTO_ACCOUNT_ID" not in os.environ
        assert boto3.client("sqs").create_queue(QueueName="mine")["QueueUrl"].split("/")[-2] == ME
