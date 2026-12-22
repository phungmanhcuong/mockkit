"""Design C, the rest: the status of an error stub that names none, for the codes the audit found wrong (B5), and the
note for a code the called operation does not declare. `data/error-status.json` names the AWS page of each number."""

import json

import boto3
import botocore.config
import botocore.exceptions
import pytest

from mockkit import AwsMock, Kit, MockError
from mockkit.cli import main

R = "us-east-1"
CALLS = {
    "s3": ("HeadObject", {"Bucket": "b", "Key": "k"}),
    "kms": ("Decrypt", {"CiphertextBlob": b"x"}),
    "secretsmanager": ("GetSecretValue", {"SecretId": "s"}),
    "events": ("PutRule", {"Name": "r"}),
    "dynamodb": ("GetItem", {"TableName": "t", "Key": {"pk": {"S": "x"}}}),
    "textract": ("GetDocumentAnalysis", {"JobId": "j"}),
    "sns": ("Publish", {"TopicArn": "arn:aws:sns:us-east-1:123456789012:t", "Message": "m"}),
    "lambda": ("GetFunction", {"FunctionName": "f"}),
    "ec2": ("RunInstances", {"MinCount": 1, "MaxCount": 1}),
    "sts": ("GetCallerIdentity", {}),
}


def answer(service, code, total=3, **error):
    """(status, tries) of a standard-mode client for an error stub without a status."""
    operation, params = CALLS[service]
    stub = {
        "service": service,
        "operation": operation,
        "error": {"code": code, "unmodeled": True, **error},
        "times": 10,
    }
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": [stub]})
    config = botocore.config.Config(retries={"mode": "standard", "total_max_attempts": total}, region_name=R)
    client = boto3.client(service, config=config)
    with kit, pytest.raises(botocore.exceptions.ClientError) as e:
        getattr(client, botocore.xform_name(operation))(**params)
    return e.value.response["ResponseMetadata"]["HTTPStatusCode"], len(kit.aws.calls)


@pytest.mark.parametrize(
    "service,code,status",
    [
        ("s3", "InternalError", 500),  # the S3 table of error codes
        ("s3", "SlowDown", 503),
        ("s3", "ServiceUnavailable", 503),
        ("s3", "RequestTimeout", 400),  # retried for its code
        ("kms", "KMSInternalException", 500),  # these four: `"fault": true` in the botocore model, 500 on the API page
        ("kms", "KeyUnavailableException", 500),
        ("secretsmanager", "InternalServiceError", 500),
        ("events", "InternalException", 500),
        ("textract", "ThrottlingException", 500),
        ("lambda", "RequestTimeout", 408),
        ("sns", "ServiceUnavailableException", 503),
        ("ec2", "InsufficientInstanceCapacity", 500),
    ],
)
def test_codes_aws_sdks_retry_are_retried_with_their_documented_status(service, code, status):
    assert answer(service, code) == (status, 3)


@pytest.mark.parametrize(
    "service,code,status",
    [
        ("s3", "PreconditionFailed", 412),
        ("s3", "NoSuchBucketPolicy", 404),
        ("s3", "404", 404),  # a HEAD answer has no body: the code is the status
        ("s3", "403", 403),
        ("s3", "AccessDenied", 403),
        ("sts", "AccessDenied", 403),
        ("dynamodb", "AccessDeniedException", 400),  # AWS JSON
        ("lambda", "AccessDeniedException", 403),  # REST
        ("sns", "ExpiredTokenException", 403),
        ("dynamodb", "ConditionalCheckFailedException", 400),
    ],
)
def test_other_codes_get_their_documented_status_and_one_try(service, code, status):
    assert answer(service, code) == (status, 1)


def test_a_status_in_the_stub_wins_over_the_table():
    assert answer("s3", "InternalError", status=599)[0] == 599


def test_a_documented_code_the_model_lacks_says_what_to_add():
    stub = {"service": "s3", "operation": "GetObject", "error": {"code": "InternalError"}}
    with pytest.raises(MockError, match='AWS documents it: add `"unmodeled": true`'):
        AwsMock([stub])


PAGES = ("https://docs.aws.amazon.com/", "https://github.com/boto/botocore/", "botocore ")


def test_every_group_of_the_table_names_its_page_and_a_date():
    from pathlib import Path

    import mockkit

    groups = json.loads((Path(mockkit.__file__).parent / "data" / "error-status.json").read_text())
    seen = set()
    for g in groups:
        assert g["for"] == "any" or g["for"].split(":")[0] in ("protocol", "service"), g["for"]
        assert g.get("unverified") or g["source"].startswith(PAGES), g["source"]
        assert g["checked"][:2] == "20"
        for status, codes in g.get("status", {}).items():
            for code in codes:
                assert 300 <= int(status) <= 599 and (g["for"], code) not in seen, code
                seen.add((g["for"], code))


# -- a code the operation does not declare -----------------------------------------------------------------------------


def stub(operation, code, **error):
    return {"service": "dynamodb", "operation": operation, "error": {"code": code, **error}, "lenient": True}


def notes(*stubs):
    kit = Kit(settle=0)
    kit.load_doc({"aws": list(stubs)})
    return kit.notes()


def test_a_code_the_operation_does_not_declare_is_noted():
    (note,) = notes(stub("GetItem", "ConditionalCheckFailedException"))
    assert "dynamodb.GetItem does not declare ConditionalCheckFailedException" in note
    assert "ResourceNotFoundException" in note  # what it does declare


@pytest.mark.parametrize(
    "stub",
    [
        stub("PutItem", "ConditionalCheckFailedException"),
        stub("GetItem", "ThrottlingException"),
        stub("GetItem", "ServiceUnavailable"),
        stub("GetItem", "ConditionalCheckFailedException", unmodeled=True),  # the author has said so
        {"service": "s3", "operation": "PutObject", "error": {"code": "NoSuchBucket"}},  # in the S3 table
        {"service": "s3", "operation": "HeadObject", "error": {"code": "404"}},
    ],
)
def test_declared_common_and_marked_codes_are_not_noted(stub):
    assert notes(stub) == []


def test_the_note_is_in_the_end_report_and_in_check_and_breaks_nothing(pytester, monkeypatch, capsys):
    monkeypatch.setenv("AWS_DEFAULT_REGION", R)
    pytester.makeini("[pytest]\nfilterwarnings = error\n")
    pytester.makefile(".json", stubs=json.dumps({"aws": [stub("GetItem", "ConditionalCheckFailedException")]}))
    pytester.makepyfile(
        'import pytest\npytestmark = pytest.mark.mockkit("stubs.json")\ndef test_a(): pass\ndef test_b(): pass\n'
    )
    result = pytester.runpytest("-p", "no:cacheprovider")
    result.assert_outcomes(passed=2)
    text = result.stdout.str()
    assert "mockkit notes" in text and text.count("does not declare ConditionalCheckFailedException") == 1
    capsys.readouterr()
    assert main(["check", str(pytester.path / "stubs.json")]) == 0
    assert "note: stubs.json#aws[0]: dynamodb.GetItem does not declare" in capsys.readouterr().out
