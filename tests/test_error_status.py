"""Roadmap 1.2 (design C): an error stub with no `status` gets the status AWS gives that error, so the SDK's own
retry rules behave as they do against the real service."""

import boto3
import botocore.config
import botocore.exceptions
import pytest

from mockkit import Kit

R = "us-east-1"
ONE = botocore.config.Config(retries={"mode": "standard", "max_attempts": 1}, region_name=R)
CFG = botocore.config.Config(retries={"mode": "standard", "total_max_attempts": 3}, region_name=R)


def err_stub(service, op, code, **extra):
    return {"service": service, "operation": op, "error": {"code": code, **extra}}


@pytest.mark.parametrize(
    "code,status",
    [
        ("InternalFailure", 500),
        ("InternalServerError", 500),
        ("ServiceUnavailable", 503),
        ("ThrottlingException", 400),
        ("AccessDeniedException", 400),
    ],
)
def test_common_unmodeled_codes_get_their_usual_status(code, status):
    kit = Kit(settle=0, strict=False)
    stub = err_stub("dynamodb", "GetItem", code, unmodeled=True)
    stub["times"] = 10
    kit.load_doc({"aws": [stub]})
    with kit:
        with pytest.raises(botocore.exceptions.ClientError) as e:
            boto3.client("dynamodb", config=ONE).get_item(TableName="t", Key={"pk": {"S": "x"}})
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == status


def test_service_unavailable_without_status_is_retried_by_a_standard_client():
    kit = Kit(settle=0, strict=False)
    stub = err_stub("dynamodb", "GetItem", "ServiceUnavailable", unmodeled=True)
    stub["times"] = 10
    kit.load_doc({"aws": [stub]})
    with kit, pytest.raises(botocore.exceptions.ClientError):
        boto3.client("dynamodb", config=CFG).get_item(TableName="t", Key={"pk": {"S": "x"}})
    assert [c["operation"] for c in kit.aws.calls].count("GetItem") == 3  # total_max_attempts=3: 1 try + 2 retries


def test_a_modeled_error_takes_the_status_of_its_shape():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [err_stub("s3", "GetObject", "NoSuchKey")]})
    with kit:
        with pytest.raises(botocore.exceptions.ClientError) as e:
            boto3.client("s3", region_name=R).get_object(Bucket="b", Key="k")
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404


def test_an_explicit_status_still_wins():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [err_stub("s3", "GetObject", "NoSuchKey", status=410)]})
    with kit:
        with pytest.raises(botocore.exceptions.ClientError) as e:
            boto3.client("s3", region_name=R).get_object(Bucket="b", Key="k")
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 410
