"""A topic, a queue behind a filter policy: moto routes the messages, and the test says which ones are dropped."""

import json

import boto3
import pytest

from mockkit.story import feature

pytestmark = feature("Fulfilment")


def publish(topic, kind, message):
    """The code under test."""
    attributes = {"kind": {"DataType": "String", "StringValue": kind}}
    boto3.client("sns").publish(TopicArn=topic, Message=json.dumps(message), MessageAttributes=attributes)


def sns_message(event):
    """The queue holds the SNS envelope; the message is text inside it."""
    return json.loads(json.loads(event["Records"][0]["body"])["Message"])


@pytest.mark.mockkit(moto=["sns", "sqs"])
def test_only_orders_reach_the_warehouse(story, mockkit):
    """The warehouse packs orders. A refund on the same topic is not for it."""
    topic, packed = mockkit.topic("sales"), []
    mockkit.queue("pack")
    mockkit.subscription("sales", "pack", filter_policy={"kind": ["order"]})
    story.on("pack", "the warehouse packs", lambda event, context: packed.append(sns_message(event)))
    story.when("Ann orders", publish, topic, "order", {"id": 1})
    story.when("Bob returns a kettle", publish, topic, "refund", {"id": 2})
    with story.then("only the order is packed"):
        assert packed == [{"id": 1}]
        assert story.dropped("sns:sales") == ['{"id": 2}']
