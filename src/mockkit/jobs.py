"""Asynchronous AWS jobs as a scripted sequence of answers (roadmap 5.6, design O): Step Functions executions and
Textract jobs. No state machine and no OCR: the test says which statuses the job goes through and what it ends with.

Each function returns a list of AWS stubs, plain JSON, for a mock file's `aws` section or `Kit.load_doc({"aws": ...})`.
Two jobs in one test: call the function twice with different ids; the starts are used in order."""

from __future__ import annotations

import json
import zlib
from typing import TYPE_CHECKING, Any

from .spec import MockError

if TYPE_CHECKING:
    from botocore.model import OperationModel

SFN_STATUSES = ("RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED", "PENDING_REDRIVE")
SFN_TERMINAL = ("SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED")
SFN_SYNC = ("SUCCEEDED", "FAILED", "TIMED_OUT")
TEXTRACT_STATUSES = ("IN_PROGRESS", "SUCCEEDED", "FAILED", "PARTIAL_SUCCESS")
TEXTRACT_WITH_RESULTS = ("SUCCEEDED", "PARTIAL_SUCCESS")
PAGE = 1000  # Textract returns up to 1,000 blocks per Get call
# kind -> Start and Get operation, the list the job returns, and the largest page, which is also the default one:
# https://docs.aws.amazon.com/textract/latest/dg/API_GetDocumentAnalysis.html (1,000), API_GetExpenseAnalysis.html (20)
# and API_GetLendingAnalysis.html (30)
TEXTRACT = {
    "analysis": ("StartDocumentAnalysis", "GetDocumentAnalysis", "Blocks", PAGE),
    "detection": ("StartDocumentTextDetection", "GetDocumentTextDetection", "Blocks", PAGE),
    "expense": ("StartExpenseAnalysis", "GetExpenseAnalysis", "ExpenseDocuments", 20),
    "lending": ("StartLendingAnalysis", "GetLendingAnalysis", "Results", 30),
}
# https://docs.aws.amazon.com/textract/latest/dg/API_StartDocumentAnalysis.html (code, and the text as documented there)
MISMATCH = {
    "code": "IdempotentParameterMismatchException",
    "message": "A ClientRequestToken input parameter was reused with an operation, but at least one of the other input "
    "parameters is different from the previous call to the operation.",
}
MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:machine"
START, STOP = "1970-01-01T00:00:00Z", "1970-01-01T00:00:01Z"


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


def _result(status: str, output: Any, error: str, cause: str) -> dict[str, Any]:
    """What goes with a status: `output` is set only when the execution succeeds
    (https://docs.aws.amazon.com/step-functions/latest/apireference/API_DescribeExecution.html)."""
    if status == "SUCCEEDED":
        return {"output": json.dumps(output)}
    return {"error": error, "cause": cause} if status == "FAILED" else {}


def execution(
    statuses: tuple[str, ...] = ("RUNNING", "SUCCEEDED"),
    *,
    arn: str | None = None,
    name: str | None = None,
    state_machine_arn: str = MACHINE,
    output: Any = None,
    error: str = "States.TaskFailed",
    cause: str = "the task failed",
    input: Any = None,
) -> list[dict]:
    """One `StartExecution`, then one `DescribeExecution` answer per status, in order; the last status repeats.
    `name`: the name the code gives the execution; the start must send it, and the ARN ends with it. Without it the
    ARN ends with `run-1` whatever the code sends, so give each of two executions its own `name` or `arn`.
    `input`: what the start must send, compared as JSON.
    `output` (any JSON value; None is `null`) goes with SUCCEEDED as the JSON text Step Functions returns; `error` and
    `cause` with FAILED. Statuses that end with ABORTED also answer `StopExecution`."""
    _sequence(statuses, SFN_STATUSES, SFN_TERMINAL, "execution")
    arn = arn or f"{state_machine_arn.replace(':stateMachine:', ':execution:')}:{name or 'run-1'}"
    last = arn.rsplit(":", 1)[-1]
    if name not in (None, last):
        raise MockError(f"execution: the arn ends with {last!r}, not with the name {name!r}; give one of them")
    start = {
        "service": "stepfunctions",
        "operation": "StartExecution",
        "times": 1,  # the next start belongs to the next job of the test
        "response": {"executionArn": arn, "startDate": START},
    }
    sent = {**({"name": name} if name else {}), **({"input": {"$json": input}} if input is not None else {})}
    stubs: list[dict] = [{**start, "match": sent} if sent else start]
    for i, status in enumerate(statuses):
        body: dict[str, Any] = {
            "executionArn": arn,
            "stateMachineArn": state_machine_arn,
            "name": last,
            "status": status,
            "startDate": START,
            **({"stopDate": STOP} if status in SFN_TERMINAL else {}),
            **_result(status, output, error, cause),
        }
        stub = _about("stepfunctions", "DescribeExecution", {"executionArn": arn}, body)
        stubs.append(stub if i == len(statuses) - 1 else {**stub, "times": 1})
    if statuses[-1] == "ABORTED":
        stubs.append(_about("stepfunctions", "StopExecution", {"executionArn": arn}, {"stopDate": STOP}))
    return stubs


def sync_execution(
    status: str = "SUCCEEDED",
    *,
    name: str = "run-1",
    state_machine_arn: str = MACHINE,
    output: Any = None,
    error: str = "States.TaskFailed",
    cause: str = "the task failed",
) -> list[dict]:
    """One `StartSyncExecution` of an Express state machine: the call returns when the execution has ended. A failed one
    is also a normal answer (HTTP 200) with `status`, `error` and `cause`, so the code must look at `status`:
    https://docs.aws.amazon.com/step-functions/latest/apireference/API_StartSyncExecution.html"""
    _sequence((status,), SFN_SYNC, SFN_SYNC, "sync_execution")
    body = {
        # `express` is documented; that an id made by AWS follows the name is unverified
        "executionArn": f"{state_machine_arn.replace(':stateMachine:', ':express:')}:{name}:express-1",
        "stateMachineArn": state_machine_arn,
        "name": name,
        "status": status,
        "startDate": START,
        "stopDate": STOP,
        **_result(status, output, error, cause),
    }
    return [{"service": "stepfunctions", "operation": "StartSyncExecution", "times": 1, "response": body}]


def textract_job(
    kind: str = "analysis",
    statuses: tuple[str, ...] = ("IN_PROGRESS", "SUCCEEDED"),
    *,
    job_id: str = "job-1",
    blocks: list[dict] | None = None,
    message: str = "the job failed",
    match: dict | None = None,
) -> list[dict]:
    """One `Start…`, then one `Get…` answer per status, in order; the last status repeats. `kind` is "analysis",
    "detection", "expense" or "lending". `blocks` is the list the job returns (`Blocks`; `ExpenseDocuments` for expense,
    `Results` for lending): it comes with SUCCEEDED and PARTIAL_SUCCESS only, in pages of the `MaxResults` the code
    asks for, 1,000 at most (expense 20, lending 30). A start with a `ClientRequestToken` seen before returns the same
    `JobId`; with other parameters it is Textract's error. `match` is what the start must ask for, e.g.
    `{"DocumentLocation": {"S3Object": {"Name": "scan.pdf"}}}`."""
    if kind not in TEXTRACT:
        raise MockError(f"textract_job: kind is one of {list(TEXTRACT)}, not {kind!r}")
    _sequence(statuses, TEXTRACT_STATUSES, ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS"), "textract job")
    start_op, get_op, member, size = TEXTRACT[kind]
    start = {
        "service": "textract",
        "operation": start_op,
        "times": 1,  # the next start belongs to the next job of the test
        "idempotent": "ClientRequestToken",
        "response": {"JobId": job_id},
    }
    if match is not None:
        start["match"] = match
    stubs: list[dict] = [start]
    for i, status in enumerate(statuses):
        body: dict[str, Any] = {"JobStatus": status, "DocumentMetadata": {"Pages": 1}}
        if status == "FAILED":
            body["StatusMessage"] = message
        stub = _about("textract", get_op, {"JobId": job_id}, body)
        if blocks and status in TEXTRACT_WITH_RESULTS:
            body[member] = blocks
            stub["paged"] = {"list": member, "size": size}
        stubs.append(stub if i == len(statuses) - 1 else {**stub, "times": 1})
    return stubs


def _about(service: str, operation: str, match: dict, response: dict) -> dict[str, Any]:
    """A stub the code may leave unused: a test need not poll to the end."""
    return {"service": service, "operation": operation, "match": match, "response": response, "lenient": True}


# -- the stub keys `idempotent` and `paged` (see docs/reference.md) ---------------------------------------------------


def check(e: dict, model: OperationModel) -> None:
    """At load: the parameter, the error and the list the two keys rely on exist in the botocore model."""
    src, inputs = e["_src"], model.input_shape.members if model.input_shape else {}
    if ("idempotent" in e or "paged" in e) and ("error" in e or "from_document" in e):
        raise MockError(f"{src}: `idempotent` or `paged` goes with `response`")
    if "idempotent" in e:
        if not isinstance(e["idempotent"], str) or e["idempotent"] not in inputs:
            raise MockError(
                f"{src}: `idempotent` names a request parameter of {model.name}, e.g. ClientRequestToken; "
                f"got {e['idempotent']!r}"
            )
        if MISMATCH["code"] not in {s.name for s in model.error_shapes}:
            raise MockError(f"{src}: `idempotent`: {model.name} has no {MISMATCH['code']}, so its rule is another one")
    if "paged" in e:
        p = e["paged"]
        size = p.get("size") if isinstance(p, dict) and set(p) == {"list", "size"} else None
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise MockError(f'{src}: `paged` is {{"list": "Blocks", "size": 1000}} (the largest page); got {p!r}')
        if not {"MaxResults", "NextToken"} <= set(inputs):
            raise MockError(f"{src}: `paged`: {model.name} takes no MaxResults and NextToken")
        if not isinstance(e.get("response", {}).get(p["list"]), list):
            raise MockError(f"{src}: `paged` names a list in the response; {p['list']!r} is not one")


def started_before(entries: list[dict], service: str, operation: str, request: dict, region: str) -> dict | None:
    """`idempotent`: the stub that answered an earlier call with this token (it answers again, and `times` does not
    count it), or the service's error when the other parameters differ. None: a token not seen before."""
    for e in entries:
        if e["service"] == service and e["operation"] == operation and "idempotent" in e:
            earlier = e.get("_tokens", {}).get((region, request.get(e["idempotent"])))
            if earlier is not None:
                if earlier == request:
                    return e
                return {"service": service, "operation": operation, "_src": e["_src"], "error": MISMATCH}
    return None


def keep_token(e: dict, request: dict, region: str) -> None:
    if request.get(e.get("idempotent")) is not None:
        e.setdefault("_tokens", {})[region, request[e["idempotent"]]] = request


def page(e: dict, request: dict) -> dict:
    """`paged`: the part of the response's list that `MaxResults` and `NextToken` ask for."""
    name, size = e["paged"]["list"], min(request.get("MaxResults") or e["paged"]["size"], e["paged"]["size"])
    mark = f"{zlib.crc32(json.dumps(e.get('match', {}), sort_keys=True).encode()):08x}"  # not another job's token
    items, token, start = e["response"][name], request.get("NextToken"), 0
    if token is not None:
        given, _, after = str(token).partition("-")
        if given != mark or not after.isdigit():
            raise MockError(f"{e['_src']}: NextToken {token!r} was not issued by this stub")
        start = int(after)
    end = start + size
    more = {"NextToken": f"{mark}-{end}"} if end < len(items) else {}
    return {**e["response"], name: items[start:end], **more}
