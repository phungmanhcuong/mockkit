"""Roadmap 5.6 (design O): scripted statuses for Step Functions executions and Textract jobs."""

import json

import boto3
import pytest

from mockkit import Kit, MockError, jobs

R = "us-east-1"


def kit_with(stubs):
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": stubs})
    return kit


def test_an_execution_runs_then_succeeds_and_the_last_status_repeats():
    kit = kit_with(jobs.execution(("RUNNING", "RUNNING", "SUCCEEDED"), output={"total": 7}))
    sfn = boto3.client("stepfunctions", region_name=R)
    with kit:
        arn = sfn.start_execution(stateMachineArn="arn:aws:states:us-east-1:123456789012:stateMachine:machine")[
            "executionArn"
        ]
        seen = [sfn.describe_execution(executionArn=arn) for _ in range(4)]
    assert [s["status"] for s in seen] == ["RUNNING", "RUNNING", "SUCCEEDED", "SUCCEEDED"]
    assert json.loads(seen[2]["output"]) == {"total": 7} and "stopDate" in seen[2] and "stopDate" not in seen[0]


def test_a_failed_execution_carries_error_and_cause():
    kit = kit_with(jobs.execution(("RUNNING", "FAILED"), error="Pricing.Unavailable", cause="no price"))
    sfn = boto3.client("stepfunctions", region_name=R)
    with kit:
        arn = sfn.start_execution(stateMachineArn="arn:aws:states:us-east-1:123456789012:stateMachine:machine")[
            "executionArn"
        ]
        sfn.describe_execution(executionArn=arn)
        done = sfn.describe_execution(executionArn=arn)
    assert (done["status"], done["error"], done["cause"]) == ("FAILED", "Pricing.Unavailable", "no price")


def test_a_textract_job_goes_through_in_progress_to_succeeded_with_blocks():
    blocks = [{"BlockType": "LINE", "Id": str(i), "Text": f"l{i}"} for i in range(2500)]
    kit = kit_with(jobs.textract_job("analysis", ("IN_PROGRESS", "SUCCEEDED"), blocks=blocks))
    tx = boto3.client("textract", region_name=R)
    with kit:
        job = tx.start_document_analysis(
            DocumentLocation={"S3Object": {"Bucket": "bkt", "Name": "n"}}, FeatureTypes=["TABLES"]
        )["JobId"]
        first = tx.get_document_analysis(JobId=job)
        assert first["JobStatus"] == "IN_PROGRESS" and "Blocks" not in first
        got, token, pages = [], None, 0
        while True:
            page = tx.get_document_analysis(JobId=job, **({"NextToken": token} if token else {}))
            got += page["Blocks"]
            pages += 1
            token = page.get("NextToken")
            if not token:
                break
    assert pages == 3 and len(got) == 2500 and got[0]["Id"] == "0" and got[-1]["Id"] == "2499"


def test_a_failed_textract_job_has_a_message_and_a_detection_job_uses_its_own_operations():
    kit = kit_with(jobs.textract_job("detection", ("IN_PROGRESS", "FAILED"), message="bad scan"))
    tx = boto3.client("textract", region_name=R)
    with kit:
        job = tx.start_document_text_detection(DocumentLocation={"S3Object": {"Bucket": "bkt", "Name": "n"}})["JobId"]
        assert tx.get_document_text_detection(JobId=job)["JobStatus"] == "IN_PROGRESS"
        done = tx.get_document_text_detection(JobId=job)
    assert (done["JobStatus"], done["StatusMessage"]) == ("FAILED", "bad scan")


@pytest.mark.parametrize(
    "call,match",
    [
        (lambda: jobs.execution(("RUNNING", "DONE")), "not statuses of the service"),
        (lambda: jobs.execution(()), "at least one status"),
        (lambda: jobs.execution(("SUCCEEDED", "RUNNING")), "has ended"),
        (lambda: jobs.textract_job("analysis", ("SUCCEEDED", "IN_PROGRESS")), "has ended"),
        (lambda: jobs.textract_job("other"), "kind is"),
    ],
)
def test_an_impossible_sequence_is_refused(call, match):
    with pytest.raises(MockError, match=match):
        call()


def test_a_start_says_what_it_expects():
    """Without it a job for any document, or an execution with any input, would do."""
    scan = {"DocumentLocation": {"S3Object": {"Name": "a.pdf"}}}
    with Kit() as kit:
        kit.load_doc({"aws": jobs.textract_job("detection", ("SUCCEEDED",), match=scan)})
        kit.load_doc({"aws": jobs.execution(("SUCCEEDED",), name="n-1", input={"order": 1, "gift": True})}, name="sfn")
        textract, sfn = boto3.client("textract", region_name=R), boto3.client("stepfunctions", region_name=R)
        machine = "arn:aws:states:us-east-1:123456789012:stateMachine:pack"
        start = {"stateMachineArn": machine, "name": "n-1"}
        with kit.expect_no_stub(), pytest.raises(MockError, match=r"Name: stub wants 'a\.pdf', request has 'b\.pdf'"):
            textract.start_document_text_detection(DocumentLocation={"S3Object": {"Bucket": "scans", "Name": "b.pdf"}})
        with kit.expect_no_stub(), pytest.raises(MockError, match=r"input\.\$json\.order: stub wants 1, request has 2"):
            sfn.start_execution(**start, input='{"order": 2, "gift": true}')
        textract.start_document_text_detection(DocumentLocation={"S3Object": {"Bucket": "scans", "Name": "a.pdf"}})
        sfn.start_execution(**start, input='{"gift": true, "order": 1}')
