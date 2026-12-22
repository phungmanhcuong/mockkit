"""Long jobs (design O): every job has its own id, a start with the same token is the same job, results are paged the
way Textract pages them, and the answers carry what AWS documents for each status."""

import json

import boto3
import pytest
from botocore.exceptions import ClientError

from mockkit import Kit, MockError, jobs

KEYS = {"region_name": "us-east-1", "aws_access_key_id": "x", "aws_secret_access_key": "x"}
MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:machine"
DOC = {"DocumentLocation": {"S3Object": {"Bucket": "bkt", "Name": "a.pdf"}}}
OTHER = {"DocumentLocation": {"S3Object": {"Bucket": "bkt", "Name": "b.pdf"}}}


@pytest.fixture
def sfn():
    return boto3.client("stepfunctions", **KEYS)


@pytest.fixture
def tx():
    return boto3.client("textract", **KEYS)


def kit_with(*stubs, strict=True):
    kit = Kit(settle=0, strict=strict)
    kit.load_doc({"aws": json.loads(json.dumps([s for job in stubs for s in job]))})  # plain JSON: fits a mock file
    return kit


def lines(n, prefix="b"):
    return [{"BlockType": "LINE", "Id": f"{prefix}{i}", "Text": "x"} for i in range(n)]


# -- Step Functions --------------------


def test_two_executions_in_one_test_have_their_own_arn_and_statuses(sfn):
    a = jobs.execution(("RUNNING", "SUCCEEDED"), arn="arn:aws:states:us-east-1:123456789012:execution:machine:A")
    b = jobs.execution(("FAILED",), arn="arn:aws:states:us-east-1:123456789012:execution:machine:B")
    with kit_with(a, b) as kit:
        first, second = (sfn.start_execution(stateMachineArn=MACHINE)["executionArn"] for _ in range(2))
        assert (first[-2:], second[-2:]) == (":A", ":B")
        assert sfn.describe_execution(executionArn=second)["status"] == "FAILED"
        assert [sfn.describe_execution(executionArn=first)["status"] for _ in range(3)] == ["RUNNING"] + 2 * [
            "SUCCEEDED"
        ]
        with kit.expect_no_stub(), pytest.raises(MockError, match="used up"):  # a third start has no job
            sfn.start_execution(stateMachineArn=MACHINE)


def test_the_name_the_code_gives_ends_the_arn_and_picks_the_job(sfn):
    machine = MACHINE.replace("stateMachine:machine", "stateMachine:billing")
    stubs = [jobs.execution(("SUCCEEDED",), name=n, output=n, state_machine_arn=machine) for n in ("mon", "tue")]
    with kit_with(*stubs) as kit:
        arn = sfn.start_execution(stateMachineArn=machine, name="tue")["executionArn"]
        assert arn == "arn:aws:states:us-east-1:123456789012:execution:billing:tue"
        got = sfn.describe_execution(executionArn=arn)
        assert (got["name"], json.loads(got["output"])) == ("tue", "tue")
        with kit.expect_no_stub(), pytest.raises(MockError, match="stub wants 'mon', request has 'wed'"):
            sfn.start_execution(stateMachineArn=machine, name="wed")
        sfn.start_execution(stateMachineArn=machine, name="mon")
    with pytest.raises(MockError, match="ends with 'A', not with the name 'B'"):
        jobs.execution(arn="arn:aws:states:us-east-1:123456789012:execution:machine:A", name="B")


def test_a_succeeded_execution_always_has_output_and_no_other_status_has(sfn):
    with kit_with(jobs.execution(("RUNNING", "SUCCEEDED")), strict=False):
        arn = sfn.start_execution(stateMachineArn=MACHINE)["executionArn"]
        running, done = (sfn.describe_execution(executionArn=arn) for _ in range(2))
    assert "output" not in running and json.loads(done["output"]) is None


def test_an_execution_that_ends_aborted_can_be_stopped(sfn):
    with kit_with(jobs.execution(("RUNNING", "ABORTED"))):
        arn = sfn.start_execution(stateMachineArn=MACHINE)["executionArn"]
        assert sfn.describe_execution(executionArn=arn)["status"] == "RUNNING"
        assert "stopDate" in sfn.stop_execution(executionArn=arn, cause="too late")
        assert sfn.describe_execution(executionArn=arn)["status"] == "ABORTED"
    with kit_with(jobs.execution(("RUNNING",))) as kit:
        arn = sfn.start_execution(stateMachineArn=MACHINE)["executionArn"]
        with kit.expect_no_stub(), pytest.raises(MockError, match="no stub for stepfunctions.StopExecution"):
            sfn.stop_execution(executionArn=arn)


def test_a_synchronous_express_execution_is_one_call(sfn):
    ok, bad = jobs.sync_execution(output={"total": 7}), jobs.sync_execution("FAILED", error="NoPrice", cause="none")
    with kit_with(ok, bad):
        done = sfn.start_sync_execution(stateMachineArn=MACHINE, input="{}")
        failed = sfn.start_sync_execution(stateMachineArn=MACHINE)
    assert (done["status"], json.loads(done["output"])) == ("SUCCEEDED", {"total": 7})
    assert ":express:machine:run-1:" in done["executionArn"]
    assert (failed["status"], failed["error"], failed["cause"]) == ("FAILED", "NoPrice", "none")
    assert "output" not in failed and failed["ResponseMetadata"]["HTTPStatusCode"] == 200
    with pytest.raises(MockError, match="not statuses of the service"):
        jobs.sync_execution("RUNNING")


# -- Textract --------------------


def test_two_textract_jobs_in_one_test_have_their_own_id_and_blocks(tx):
    a = jobs.textract_job("detection", ("SUCCEEDED",), job_id="A", blocks=lines(1, "a"))
    b = jobs.textract_job("detection", ("IN_PROGRESS", "SUCCEEDED"), job_id="B", blocks=lines(2, "b"))
    with kit_with(a, b):
        ids = [tx.start_document_text_detection(**DOC)["JobId"] for _ in range(2)]
        assert ids == ["A", "B"]
        assert tx.get_document_text_detection(JobId="B")["JobStatus"] == "IN_PROGRESS"
        assert [x["Id"] for x in tx.get_document_text_detection(JobId="A")["Blocks"]] == ["a0"]
        assert [x["Id"] for x in tx.get_document_text_detection(JobId="B")["Blocks"]] == ["b0", "b1"]


def test_a_start_with_the_same_token_is_the_same_job(tx):
    a, b = (jobs.textract_job("detection", ("SUCCEEDED",), job_id=i) for i in "AB")
    with kit_with(a, b):
        start = tx.start_document_text_detection
        assert [start(**DOC, ClientRequestToken=t)["JobId"] for t in ("t1", "t2", "t1", "t2", "t1")] == list("ABABA")


def test_a_token_reused_with_other_parameters_is_the_aws_error(tx):
    a, b = (jobs.textract_job("detection", ("SUCCEEDED",), job_id=i) for i in "AB")
    c = jobs.textract_job("expense", ("SUCCEEDED",), job_id="C")
    with kit_with(a, b, c):
        assert tx.start_document_text_detection(**DOC, ClientRequestToken="t1")["JobId"] == "A"
        with pytest.raises(ClientError) as e:
            tx.start_document_text_detection(**OTHER, ClientRequestToken="t1")
        assert e.value.response["Error"]["Code"] == "IdempotentParameterMismatchException"
        assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400
        assert tx.start_expense_analysis(**DOC, ClientRequestToken="t1")["JobId"] == "C"  # another operation: a new job
        assert tx.start_document_text_detection(**OTHER, ClientRequestToken="t2")["JobId"] == "B"


def test_a_token_belongs_to_one_region(tx):
    a, b = (jobs.textract_job("detection", ("SUCCEEDED",), job_id=i) for i in "AB")
    west = boto3.client("textract", **{**KEYS, "region_name": "us-west-2"})
    with kit_with(a, b):
        ids = [c.start_document_text_detection(**DOC, ClientRequestToken="t1")["JobId"] for c in (tx, west, tx)]
    assert ids == ["A", "B", "A"]


def test_the_first_page_can_be_read_again_and_max_results_sets_the_page_size(tx):
    with kit_with(jobs.textract_job("analysis", ("IN_PROGRESS", "SUCCEEDED"), blocks=lines(2500))):
        job = tx.start_document_analysis(**DOC, FeatureTypes=["TABLES"])["JobId"]
        get = tx.get_document_analysis
        assert "Blocks" not in get(JobId=job)
        first = get(JobId=job)  # the poll that finds the job done, then the read from the start
        assert get(JobId=job)["Blocks"] == first["Blocks"] and len(first["Blocks"]) == 1000
        small = get(JobId=job, MaxResults=10)
        assert [x["Id"] for x in small["Blocks"]] == [f"b{i}" for i in range(10)]
        after = get(JobId=job, MaxResults=7, NextToken=small["NextToken"])
        assert [x["Id"] for x in after["Blocks"]] == [f"b{i}" for i in range(10, 17)]
        assert len(get(JobId=job, MaxResults=5000)["Blocks"]) == 1000  # the documented cap
        rest = get(JobId=job, NextToken=get(JobId=job, NextToken=first["NextToken"])["NextToken"])
        assert len(rest["Blocks"]) == 500 and "NextToken" not in rest


def test_a_token_of_another_job_is_refused(tx):
    a, b = (jobs.textract_job("detection", ("SUCCEEDED",), job_id=i, blocks=lines(3)) for i in "AB")
    with kit_with(a, b, strict=False):
        assert "NextToken" not in tx.get_document_text_detection(JobId="A", MaxResults=3)  # the last page is full
        token = tx.get_document_text_detection(JobId="A", MaxResults=1)["NextToken"]
        with pytest.raises(MockError, match="NextToken .* was not issued"):
            tx.get_document_text_detection(JobId="B", MaxResults=1, NextToken=token)


def test_a_job_that_never_ends_keeps_saying_so_and_carries_no_blocks(tx):
    with kit_with(jobs.textract_job("detection", ("IN_PROGRESS",), blocks=lines(3))):
        job = tx.start_document_text_detection(**DOC)["JobId"]
        for _ in range(3):
            got = tx.get_document_text_detection(JobId=job)
            assert got["JobStatus"] == "IN_PROGRESS" and "Blocks" not in got


@pytest.mark.parametrize("kind, member, cap", [("expense", "ExpenseDocuments", 20), ("lending", "Results", 30)])
def test_expense_and_lending_jobs_page_their_own_list(tx, kind, member, cap):
    key = "ExpenseIndex" if kind == "expense" else "Page"
    items = [{key: i} for i in range(cap + 5)]
    with kit_with(jobs.textract_job(kind, ("IN_PROGRESS", "SUCCEEDED"), blocks=items)):
        job = getattr(tx, f"start_{kind}_analysis")(**DOC)["JobId"]
        get = getattr(tx, f"get_{kind}_analysis")
        assert get(JobId=job)["JobStatus"] == "IN_PROGRESS"
        first = get(JobId=job, MaxResults=1000)
        second = get(JobId=job, NextToken=first["NextToken"])
    assert (len(first[member]), len(second[member])) == (cap, 5) and "NextToken" not in second


# -- the two stub keys behind it --------------------


@pytest.mark.parametrize(
    "stub, text",
    [
        ({"operation": "StartDocumentAnalysis", "idempotent": "Token"}, "`idempotent` names a request parameter"),
        ({"operation": "StartDocumentAnalysis", "idempotent": True}, "`idempotent` names a request parameter"),
        ({"operation": "GetDocumentAnalysis", "idempotent": "JobId"}, "has no IdempotentParameterMismatchException"),
        ({"operation": "GetDocumentAnalysis", "paged": {"list": "Blocks"}}, "`paged` is"),
        ({"operation": "GetDocumentAnalysis", "paged": {"list": "Blocks", "size": 0}}, "`paged` is"),
        ({"operation": "GetDocumentAnalysis", "paged": {"list": "JobStatus", "size": 5}}, "`paged` names a list"),
        ({"operation": "StartDocumentAnalysis", "paged": {"list": "Blocks", "size": 5}}, "takes no MaxResults"),
        (
            {
                "operation": "GetDocumentAnalysis",
                "paged": {"list": "Blocks", "size": 5},
                "error": {"code": "ThrottlingException"},
            },
            "goes with `response`",
        ),
    ],
)
def test_a_wrong_idempotent_or_paged_is_a_load_error(stub, text):
    with pytest.raises(MockError, match=text):
        Kit().load_doc({"aws": [{"service": "textract", **stub}]})


def test_the_example_in_the_python_guide_runs(pytester, monkeypatch):
    import re
    from pathlib import Path

    monkeypatch.syspath_prepend(pytester.path)
    for name, value in {"DEFAULT_REGION": "us-east-1", "ACCESS_KEY_ID": "x", "SECRET_ACCESS_KEY": "x"}.items():
        monkeypatch.setenv(f"AWS_{name}", value)
    text = (Path(__file__).resolve().parents[1] / "docs" / "python-tests.md").read_text()
    (code,) = re.findall(r"## A job that takes time\n.*?```python\n(.*?)```", text, re.S)
    pytester.makepyfile(
        scanner="""
        import boto3

        def read(name):
            tx = boto3.client("textract")
            doc = {"S3Object": {"Bucket": "scans", "Name": name}}
            job = tx.start_document_text_detection(DocumentLocation=doc)["JobId"]
            while (got := tx.get_document_text_detection(JobId=job))["JobStatus"] == "IN_PROGRESS":
                pass
            return [b["Text"] for b in got["Blocks"]]
        """,
        test_guide="import pytest\nimport scanner\n" + code,
    )
    pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)
