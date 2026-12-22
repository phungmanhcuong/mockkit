"""Roadmap 5.2 (design J): a stub can belong to one Region. A client in another Region gets no answer from it, as on
AWS, where the same queue or table does not exist for that Region (conformance cases sqs.region.other-region-client
and dynamodb.region.other-region-client)."""

import boto3
import pytest

from mockkit import Kit, MockError

Q = "https://sqs.us-east-1.amazonaws.com/123456789012/q"


def kit(**stub):
    k = Kit(settle=0, strict=False)
    k.load_doc(
        {
            "aws": [
                {
                    "service": "sqs",
                    "operation": "GetQueueAttributes",
                    "response": {"Attributes": {}},
                    "lenient": True,
                    "times": 5,
                    **stub,
                }
            ]
        }
    )
    return k


def test_a_client_in_the_stubs_region_is_answered():
    with kit(region="us-east-1"):
        assert boto3.client("sqs", region_name="us-east-1").get_queue_attributes(QueueUrl=Q)["Attributes"] == {}


def test_a_client_in_another_region_gets_no_answer_and_the_reason():
    k = kit(region="us-east-1")
    with k, k.expect_no_stub(), pytest.raises(MockError) as e:
        boto3.client("sqs", region_name="us-west-2").get_queue_attributes(QueueUrl=Q)
    assert "the stub is for Region us-east-1, the client is in us-west-2" in str(e.value)


def test_a_stub_without_a_region_answers_every_region():
    with kit():
        assert boto3.client("sqs", region_name="eu-west-1").get_queue_attributes(QueueUrl=Q)


def test_two_stubs_for_two_regions_each_answer_their_own():
    k = Kit(settle=0, strict=False)
    k.load_doc(
        {
            "aws": [
                {
                    "service": "sqs",
                    "operation": "GetQueueAttributes",
                    "region": r,
                    "lenient": True,
                    "response": {"Attributes": {"QueueArn": r}},
                }
                for r in ("us-east-1", "eu-west-1")
            ]
        }
    )
    with k:
        got = [
            boto3.client("sqs", region_name=r).get_queue_attributes(QueueUrl=Q)["Attributes"]["QueueArn"]
            for r in ("eu-west-1", "us-east-1")
        ]
    assert got == ["eu-west-1", "us-east-1"]


@pytest.mark.parametrize("bad", ["", "us_east_1", "everywhere", 5])
def test_the_region_must_look_like_a_region(bad):
    with pytest.raises(MockError, match="`region` must be a Region name"):
        Kit().load_doc({"aws": [{"service": "sqs", "operation": "GetQueueAttributes", "region": bad, "response": {}}]})
