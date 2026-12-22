"""What the code sees next to the parsed answer: the status of a success, and the error code as AWS sends it, which is
not always the exception's name (conformance cases s3.delete-object.missing-key-succeeds and sqs.queue.missing)."""

import asyncio

import boto3
import botocore
import pytest
from botocore.exceptions import ClientError

from mockkit import AwsMock, Kit, MockError

R = "us-east-1"


def call(service, operation, params, **stub):
    client = boto3.client(service, region_name=R)
    with AwsMock([{"service": service, "operation": operation, **stub}]):
        return client, getattr(client, botocore.xform_name(operation))(**params)


@pytest.mark.parametrize(
    "service,operation,params,status",
    [
        ("s3", "DeleteObject", {"Bucket": "b", "Key": "k"}, 204),
        ("s3", "GetObject", {"Bucket": "b", "Key": "k"}, 200),
        ("lambda", "PublishVersion", {"FunctionName": "f"}, 201),
        ("lambda", "Invoke", {"FunctionName": "f"}, 200),
        ("dynamodb", "ListTables", {}, 200),
    ],
)
def test_a_success_has_the_status_of_the_operation(service, operation, params, status):
    assert call(service, operation, params, response={})[1]["ResponseMetadata"]["HTTPStatusCode"] == status


ERRORS = [
    # service, operation, params, what a stub may name, exception class, code on the wire
    ("sqs", "GetQueueUrl", {"QueueName": "q"}, "QueueDoesNotExist", "AWS.SimpleQueueService.NonExistentQueue"),
    ("sqs", "CreateQueue", {"QueueName": "q"}, "QueueNameExists", "QueueAlreadyExists"),
    ("sqs", "DeleteMessage", {"QueueUrl": "q", "ReceiptHandle": "h"}, "ReceiptHandleIsInvalid", None),
    ("rds", "DescribeDBInstances", {}, "DBInstanceNotFoundFault", "DBInstanceNotFound"),
    ("iam", "CreateUser", {"UserName": "u"}, "EntityAlreadyExistsException", "EntityAlreadyExists"),
    ("dynamodb", "DescribeTable", {"TableName": "t"}, "ResourceNotFoundException", None),
]


@pytest.mark.parametrize("service,operation,params,name,wire", ERRORS, ids=[e[3] for e in ERRORS])
def test_an_error_has_the_code_aws_sends_and_the_modeled_class(service, operation, params, name, wire):
    client = boto3.client(service, region_name=R)
    for written in {name, wire or name}:  # a stub may use either
        with AwsMock([{"service": service, "operation": operation, "error": {"code": written}}]) as m:
            with pytest.raises(ClientError) as e:
                getattr(client, botocore.xform_name(operation))(**params)
        assert e.value.response["Error"]["Code"] == (wire or name)
        assert type(e.value).__name__ == name and m.notes == []


def test_a_modeled_error_named_by_its_class_gets_the_models_status():
    client = boto3.client("rds", region_name=R)
    stub = {"service": "rds", "operation": "DescribeDBInstances", "error": {"code": "DBInstanceNotFoundFault"}}
    with AwsMock([stub]), pytest.raises(client.exceptions.DBInstanceNotFoundFault) as e:
        client.describe_db_instances()
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404


def test_async_clients_get_both_too():
    from aiobotocore.session import get_session

    async def go():
        async with get_session().create_client("sqs", region_name=R) as sqs:
            with pytest.raises(sqs.exceptions.QueueDoesNotExist) as e:
                await sqs.get_queue_url(QueueName="q")
            return e.value.response["Error"]["Code"]

    with AwsMock([{"service": "sqs", "operation": "GetQueueUrl", "error": {"code": "QueueDoesNotExist"}}]):
        assert asyncio.run(go()) == "AWS.SimpleQueueService.NonExistentQueue"


def test_the_limits_layer_raises_the_modeled_class():
    sqs = boto3.client("sqs", region_name=R)
    entries = [{"Id": str(i), "MessageBody": "x"} for i in range(11)]
    with Kit(settle=0, strict=False), pytest.raises(sqs.exceptions.TooManyEntriesInBatchRequest):
        sqs.send_message_batch(QueueUrl=f"https://sqs.{R}.amazonaws.com/123456789012/q", Entries=entries)


def test_a_code_that_is_neither_still_fails_at_load():
    with pytest.raises(MockError, match="not an error of sqs"):
        AwsMock([{"service": "sqs", "operation": "GetQueueUrl", "error": {"code": "NonExistentQueue"}}])


def test_an_error_answer_does_not_get_the_entries_of_a_batch_that_was_refused_in_part():
    """`Detail` that is not JSON fails its entry of a call that succeeds; a call that fails has no entries at all."""
    entry = {"Source": "s", "DetailType": "d", "Detail": "{broken"}
    stub = {"service": "events", "operation": "PutEvents", "error": {"code": "InternalException", "status": 400}}
    with AwsMock([stub]), pytest.raises(ClientError) as e:
        boto3.client("events", region_name=R).put_events(Entries=[entry])
    assert set(e.value.response) == {"Error", "ResponseMetadata"}


def test_an_event_stream_is_over_after_its_error():
    """Code that catches the error and reads on gets nothing more, as from botocore's own stream."""
    from botocore.exceptions import EventStreamError

    text = {"contentBlockDelta": {"delta": {"text": "x"}, "contentBlockIndex": 0}}
    stub = {
        "service": "bedrock-runtime",
        "operation": "ConverseStream",
        "response": {"stream": [text, {"throttlingException": {"message": "slow"}}, text]},
    }
    with AwsMock([stub]):
        stream = boto3.client("bedrock-runtime", region_name=R).converse_stream(modelId="m")["stream"]
        with pytest.raises(EventStreamError):
            list(stream)
        assert list(stream) == []
