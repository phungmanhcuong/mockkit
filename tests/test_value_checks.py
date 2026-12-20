"""Roadmap 3.2 (design B, first part): a string in a stub's answer must be one of the values the botocore model
lists for that field. Not done, on purpose: required output members (a test needs only the fields its code reads,
see answer_problems) and strict_pages (a stub's `match` on the page token already ties page N+1 to page N)."""

import boto3
import pytest

from mockkit import Kit, MockError

R = "us-east-1"


def stub(response, **kw):
    return {"service": "textract", "operation": "GetDocumentAnalysis", "response": response, **kw}


def test_a_value_the_model_does_not_list_fails_at_load_and_names_the_allowed_ones():
    with pytest.raises(MockError) as e:
        Kit().load_doc({"aws": [stub({"JobStatus": "succeeded"})]})
    text = str(e.value)
    assert "JobStatus" in text and "'succeeded' is not one of" in text and "SUCCEEDED" in text and "IN_PROGRESS" in text


def test_a_value_the_model_lists_passes():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [stub({"JobStatus": "SUCCEEDED"})]})
    with kit:
        out = boto3.client("textract", region_name=R).get_document_analysis(JobId="j")
    assert out["JobStatus"] == "SUCCEEDED"


def test_open_enums_lets_a_new_service_value_through():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [stub({"JobStatus": "PAUSED"}, open_enums=True)]})
    with kit:
        assert boto3.client("textract", region_name=R).get_document_analysis(JobId="j")["JobStatus"] == "PAUSED"


def test_open_enums_must_be_a_boolean():
    with pytest.raises(MockError, match="`open_enums` must be true or false"):
        Kit().load_doc({"aws": [stub({}, open_enums="yes")]})
