"""The set-up and clean-up behind the later cases' `needs`: a table with a sort key, a bucket and a rule that send to a
queue, a Lambda function and its SQS trigger. Every resource is tagged and named `conf-...`, as the first ones are."""

from __future__ import annotations

import contextlib
import io
import json
import os
import time
import zipfile
from dataclasses import dataclass

from .framework import FUNCTIONS, RESOURCES, ROLE, TAG, Target, _bucket, _queue

TAGS = [{"Key": k, "Value": v} for k, v in TAG.items()]


def _sorted_table(t: Target) -> str:
    ddb = t.client("dynamodb")
    name = t.unique()
    ddb.create_table(
        TableName=name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk")],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        Tags=TAGS,
    )
    ddb.get_waiter("table_exists").wait(TableName=name)
    t.cleanups.append(lambda: ddb.delete_table(TableName=name))
    return name


def _queue_arn(t: Target, url: str) -> str:
    return t.client("sqs").get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]


def _let_send(t: Target, url: str, service: str, source_arn: str) -> str:
    """The queue's policy lets one AWS service send for one resource; returns the queue's ARN."""
    arn = _queue_arn(t, url)
    statement = {
        "Effect": "Allow",
        "Principal": {"Service": f"{service}.amazonaws.com"},
        "Action": "sqs:SendMessage",
        "Resource": arn,
        "Condition": {"ArnEquals": {"aws:SourceArn": source_arn}},
    }
    policy = json.dumps({"Version": "2012-10-17", "Statement": [statement]})
    t.client("sqs").set_queue_attributes(QueueUrl=url, Attributes={"Policy": policy})
    return arn


@dataclass
class BucketQueue:
    """A bucket that sends its object-created and object-removed events to a queue."""

    bucket: str
    queue: str


def _bucket_queue(t: Target) -> BucketQueue:
    queue = _queue(t)
    bucket = _bucket(t)
    arn = _let_send(t, queue, "s3", f"arn:aws:s3:::{bucket}")
    t.client("s3").put_bucket_notification_configuration(
        Bucket=bucket,
        NotificationConfiguration={
            "QueueConfigurations": [
                {"Id": "conformance", "QueueArn": arn, "Events": ["s3:ObjectCreated:*", "s3:ObjectRemoved:*"]}
            ]
        },
    )
    t.propagate(10)
    return BucketQueue(bucket, queue)


@dataclass
class RuleQueue:
    """A rule on the default event bus with a queue as its target. It takes source `mockkit.conformance`, detail type
    `order`, a `total` above 100, and only events of this `run`."""

    rule: str
    queue: str
    run: str


def _rule_queue(t: Target) -> RuleQueue:
    events = t.client("events")
    queue = _queue(t)
    name = t.unique()
    pattern = {
        "source": ["mockkit.conformance"],
        "detail-type": ["order"],
        "detail": {"total": [{"numeric": [">", 100]}], "run": [name]},
    }
    rule_arn = events.put_rule(Name=name, EventPattern=json.dumps(pattern), State="ENABLED", Tags=TAGS)["RuleArn"]

    def drop() -> None:
        with contextlib.suppress(Exception):  # no target yet: the set-up stopped half-way
            events.remove_targets(Rule=name, Ids=["queue"])
        events.delete_rule(Name=name)

    t.cleanups.append(drop)
    arn = _let_send(t, queue, "events", rule_arn)
    events.put_targets(Rule=name, Targets=[{"Id": "queue", "Arn": arn}])
    t.propagate(30)
    return RuleQueue(name, queue, name)


@dataclass
class Function:
    """The deployed `functions/probe.py`."""

    name: str
    timeout: int = 3
    memory: int = 128


def _function(t: Target) -> Function:
    role = os.environ.get(ROLE)
    if not role:
        raise RuntimeError(f"set {ROLE} to the function's execution role (conformance/AWS-SETUP.md, step 4)")
    lam = t.client("lambda")
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as z:
        z.writestr("probe.py", (FUNCTIONS / "probe.py").read_text(encoding="utf-8"))
    f = Function(t.unique())
    lam.create_function(
        FunctionName=f.name,
        Runtime="python3.13",
        Role=role,
        Handler="probe.handler",
        Code={"ZipFile": code.getvalue()},
        Timeout=f.timeout,
        MemorySize=f.memory,
        Tags=TAG,
    )
    t.cleanups.append(lambda: lam.delete_function(FunctionName=f.name))
    lam.get_waiter("function_active_v2").wait(FunctionName=f.name)
    return f


@dataclass
class Poller:
    """A queue that triggers the function (batches of up to 10) and a queue the function reports to."""

    source: str
    results: str
    function: Function


def _poller(t: Target, report_failures: bool = False) -> Poller:
    lam, sqs = t.client("lambda"), t.client("sqs")
    f = _function(t)
    source, results = _queue(t), _queue(t)
    # not shorter than the function's timeout, or Lambda refuses the mapping; short, so a failed batch is back soon
    sqs.set_queue_attributes(QueueUrl=source, Attributes={"VisibilityTimeout": "10"})
    mapping = lam.create_event_source_mapping(
        EventSourceArn=_queue_arn(t, source),
        FunctionName=f.name,
        BatchSize=10,
        MaximumBatchingWindowInSeconds=2,
        FunctionResponseTypes=["ReportBatchItemFailures"] if report_failures else [],
        Tags=TAG,
    )["UUID"]

    def drop() -> None:
        lam.delete_event_source_mapping(UUID=mapping)
        for _ in range(30):  # it is "Deleting" for a while; the leftovers check would find it
            lam.get_event_source_mapping(UUID=mapping)  # raises once it is gone
            t.propagate(3)

    t.cleanups.append(drop)
    for _ in range(40):
        if lam.get_event_source_mapping(UUID=mapping)["State"] == "Enabled":
            break
        time.sleep(3)
    else:
        raise RuntimeError("the event source mapping was not enabled within 2 minutes")
    return Poller(source, results, f)


def _partial_poller(t: Target) -> Poller:
    """A poller with ReportBatchItemFailures."""
    return _poller(t, report_failures=True)


RESOURCES.update(
    {
        "sorted_table": (_sorted_table, "dynamodb"),
        "bucket_queue": (_bucket_queue, "s3,sqs"),
        "rule_queue": (_rule_queue, "events,sqs"),
        "function": (_function, "lambda"),
        "poller": (_poller, "lambda,sqs"),
        "partial_poller": (_partial_poller, "lambda,sqs"),
    }
)
