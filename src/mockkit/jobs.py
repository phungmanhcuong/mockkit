"""Asynchronous AWS jobs as a scripted sequence of answers (roadmap 5.6, design O): Step Functions executions and
Textract jobs. No state machine and no OCR: the test says which statuses the job goes through and what it ends with.

Each function returns a list of AWS stubs for a mock file's `aws` section or `Kit.load_doc({"aws": ...})`."""

from __future__ import annotations

import json
from typing import Any

from .spec import MockError

SFN_STATUSES = ("RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED", "PENDING_REDRIVE")
SFN_TERMINAL = ("SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED")
TEXTRACT_STATUSES = ("IN_PROGRESS", "SUCCEEDED", "FAILED", "PARTIAL_SUCCESS")
PAGE = 1000  # Textract returns up to 1,000 blocks per Get call


def _sequence(statuses: tuple[str, ...], allowed: tuple[str, ...], terminal: tuple[str, ...], what: str) -> None:
    bad = [s for s in statuses if s not in allowed]
    if bad:
        raise MockError(f"{what}: {bad} are not statuses of the service; they are {list(allowed)}")
    if not statuses:
        raise MockError(f"{what}: give at least one status")
    if any(s in terminal for s in statuses[:-1]):
        raise MockError(
            f"{what}: a job that has ended ({[s for s in statuses if s in terminal][0]}) cannot go on to {statuses}"
        )


def execution(
    statuses: tuple[str, ...] = ("RUNNING", "SUCCEEDED"),
    *,
    arn: str = "arn:aws:states:us-east-1:123456789012:execution:machine:run-1",
    state_machine_arn: str = "arn:aws:states:us-east-1:123456789012:stateMachine:machine",
    output: Any = None,
    error: str = "States.TaskFailed",
    cause: str = "the task failed",
) -> list[dict]:
    """`StartExecution`, then one `DescribeExecution` answer per status, in order; the last status repeats.
    `output` (any JSON value) goes with SUCCEEDED as the JSON text Step Functions returns; `error` and `cause` with
    FAILED."""
    _sequence(statuses, SFN_STATUSES, SFN_TERMINAL, "execution")
    name = arn.rsplit(":", 1)[-1]
    start = {
        "service": "stepfunctions",
        "operation": "StartExecution",
        "response": {"executionArn": arn, "startDate": "1970-01-01T00:00:00Z"},
    }
    stubs = [start]
    for i, status in enumerate(statuses):
        body: dict[str, Any] = {
            "executionArn": arn,
            "stateMachineArn": state_machine_arn,
            "name": name,
            "status": status,
            "startDate": "1970-01-01T00:00:00Z",
        }
        if status in SFN_TERMINAL:
            body["stopDate"] = "1970-01-01T00:00:01Z"
        if status == "SUCCEEDED" and output is not None:
            body["output"] = json.dumps(output)
        if status == "FAILED":
            body["error"], body["cause"] = error, cause
        stub: dict[str, Any] = {
            "service": "stepfunctions",
            "operation": "DescribeExecution",
            "match": {"executionArn": arn},
            "response": body,
        }
        stub["lenient"] = True
        if i < len(statuses) - 1:
            stub["times"] = 1
        stubs.append(stub)
    return stubs


def textract_job(
    kind: str = "analysis",
    statuses: tuple[str, ...] = ("IN_PROGRESS", "SUCCEEDED"),
    *,
    job_id: str = "job-1",
    blocks: list[dict] | None = None,
    message: str = "the job failed",
) -> list[dict]:
    """`Start…`, then the `Get…` answers: one per status, in order; `blocks` (the last status carries them) are
    paged by 1,000 with a `NextToken`, as Textract does. `kind` is "analysis" or "detection"."""
    if kind not in ("analysis", "detection"):
        raise MockError(f"textract_job: kind is 'analysis' or 'detection', not {kind!r}")
    _sequence(statuses, TEXTRACT_STATUSES, ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS"), "textract job")
    start_op, get_op = (
        ("StartDocumentAnalysis", "GetDocumentAnalysis")
        if kind == "analysis"
        else ("StartDocumentTextDetection", "GetDocumentTextDetection")
    )
    stubs: list[dict] = [{"service": "textract", "operation": start_op, "response": {"JobId": job_id}}]
    final = statuses[-1]
    for i, status in enumerate(statuses):
        last = i == len(statuses) - 1
        pages = (
            [blocks[n : n + PAGE] for n in range(0, len(blocks), PAGE)]
            if (last and blocks and status != "FAILED")
            else [[]]
        )
        for p, page in enumerate(pages):
            body: dict[str, Any] = {"JobStatus": status, "DocumentMetadata": {"Pages": 1}}
            if page:
                body["Blocks"] = page
            if p < len(pages) - 1:
                body["NextToken"] = f"{job_id}-page-{p + 1}"
            if status == "FAILED":
                body["StatusMessage"] = message
            match: dict[str, Any] = {"JobId": job_id}
            if p > 0:
                match["NextToken"] = f"{job_id}-page-{p}"
            stub: dict[str, Any] = {
                "service": "textract",
                "operation": get_op,
                "match": match,
                "response": body,
                "lenient": True,
            }
            if not (last and p == len(pages) - 1) or final == "IN_PROGRESS":
                stub["times"] = 1
            stubs.append(stub)
    return stubs
