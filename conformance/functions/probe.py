"""The Lambda function of the Lambda cases. `resources.py` deploys this file to AWS; in stub and flow mode the same
`handler` runs in the test process, so both sides run the same code."""

import json
import os

CONTEXT_FIELDS = (  # https://docs.aws.amazon.com/lambda/latest/dg/python-context.html
    "function_name",
    "function_version",
    "invoked_function_arn",
    "memory_limit_in_mb",
    "aws_request_id",
    "log_group_name",
    "log_stream_name",
    "identity",
    "client_context",
)


def handler(event, context):
    if "Records" in event:
        return handle_batch(event, context)
    if event.get("do") == "raise":
        raise ValueError("boom")
    return {"done": True}


def handle_batch(event, context):
    """Each message's body is a job: {"id", "do", "results": the queue the report goes to}."""
    import boto3

    jobs = [json.loads(r["body"]) for r in event["Records"]]
    receives = [int(r["attributes"]["ApproximateReceiveCount"]) for r in event["Records"]]
    report = {
        "request_id": context.aws_request_id,
        "ids": [j["id"] for j in jobs],
        "receives": receives,
        "context": {k: str(getattr(context, k)) for k in CONTEXT_FIELDS if hasattr(context, k)},
        "remaining_ms": context.get_remaining_time_in_millis(),
        "env_function_name": os.environ.get("AWS_LAMBDA_FUNCTION_NAME"),
    }
    sqs = boto3.client("sqs", region_name=os.environ["AWS_REGION"])
    sqs.send_message(QueueUrl=jobs[0]["results"], MessageBody=json.dumps(report))
    first_time = {j["id"] for j, n in zip(jobs, receives, strict=True) if n == 1}
    if any(j["do"] == "fail-first" and j["id"] in first_time for j in jobs):
        raise RuntimeError("one record failed")
    failed = [
        {"itemIdentifier": r["messageId"]}
        for r, j in zip(event["Records"], jobs, strict=True)
        if j["do"] == "report-first" and j["id"] in first_time
    ]
    return {"batchItemFailures": failed}
