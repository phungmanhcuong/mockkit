"""One case body, two targets (roadmap 2.1, design 04).

A case is a plain function `fn(target, observe)` registered with `@case(rule=..., needs=[...])`. It runs

* against real AWS (`aws`): `python -m conformance.record`, which writes `snapshots/aws/<rule>.json`;
* against mockkit with moto (`mockkit-moto`): `pytest conformance`, which compares what the case observed with the
  stored AWS snapshot and fails on any difference that `known-differences.json` does not list.

The AWS side needs credentials and is never run by the test suite. Nothing here imports mockkit until a mockkit
target is made, so the recording script runs with boto3 alone."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
SNAPSHOTS = HERE / "snapshots" / "aws"
KNOWN = HERE / "known-differences.json"
REGION = "us-east-1"
TAG = {"mockkit-conformance": "1"}

CASES: dict[str, Case] = {}


@dataclass
class Case:
    rule: str
    fn: Callable[..., None]
    needs: tuple[str, ...] = ()
    strict_message: bool = False  # also compare the error message (after transformers)
    source: str = ""  # the AWS page behind the rule

    def hash(self) -> str:
        """Changes when the case body changes: a snapshot made by another body is stale."""
        return hashlib.sha256(inspect.getsource(self.fn).encode()).hexdigest()[:12]


def case(rule: str, needs: tuple[str, ...] = (), strict_message: bool = False, source: str = "") -> Callable:
    def register(fn: Callable[..., None]) -> Callable[..., None]:
        if rule in CASES:
            raise ValueError(f"two cases for rule {rule!r}")
        CASES[rule] = Case(rule, fn, tuple(needs), strict_message, source)
        return fn

    return register


# --- what a case sees -------------------------------------------------------------------------------------------

TRANSFORMERS = [  # what legitimately differs between runs
    (re.compile(r"\b[0-9]{12}\b"), "<account>"),
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "<uuid>"),
    (re.compile(r"https://sqs\.[a-z0-9-]+\.amazonaws\.com/<account>/[\w.-]+"), "<queue-url>"),
    (re.compile(r"arn:aws[a-z-]*:[^\s\"',]+"), "<arn>"),
    (re.compile(r"conf-[0-9a-f]{8}"), "<name>"),
    (re.compile(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z?\b"), "<time>"),
]


def tidy(text: str) -> str:
    for pattern, repl in TRANSFORMERS:
        text = pattern.sub(repl, text)
    return text if len(text) <= 240 else text[:240] + " ..."


class Observe:
    """Collects what a case saw. Only named values are compared: nothing is recorded by accident."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def value(self, name: str, value: Any) -> None:
        self.data[name] = value

    def call(self, name: str, fn: Callable[[], Any]) -> Any:
        """Run one call; record `ok` with the answer's top-level keys, or the error's code, status and message."""
        from botocore.exceptions import ClientError

        try:
            out = fn()
        except ClientError as e:
            self.data[name] = {
                "outcome": "error",
                "code": e.response["Error"].get("Code"),
                "status": e.response["ResponseMetadata"].get("HTTPStatusCode"),
                "message": tidy(str(e.response["Error"].get("Message", ""))),
            }
            return None
        keys = sorted(k for k in (out or {}) if k != "ResponseMetadata")
        self.data[name] = {"outcome": "ok", "status": out["ResponseMetadata"]["HTTPStatusCode"], "keys": keys}
        return out


# --- targets ---------------------------------------------------------------------------------------------------


class Target:
    name = ""

    def __init__(self) -> None:
        self.cleanups: list[Callable[[], None]] = []

    def client(self, service: str, region: str = REGION) -> Any:
        import boto3
        from botocore.config import Config

        return boto3.client(service, region_name=region, config=Config(retries={"total_max_attempts": 1}))

    def unique(self) -> str:
        return "conf-" + uuid.uuid4().hex[:8]

    def close(self) -> None:
        for fn in reversed(self.cleanups):
            with contextlib.suppress(Exception):
                fn()
        self.cleanups.clear()


class AwsTarget(Target):
    name = "aws"


class MotoTarget(Target):
    """mockkit with moto answering every service the case names: no stubs, state kept by moto."""

    name = "mockkit-moto"

    def __init__(self, services: list[str]) -> None:
        super().__init__()
        import os

        from mockkit import Kit

        for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}.items():
            os.environ.setdefault(k, v)
        self.kit = Kit(moto=services, settle=0, strict=False)
        self.kit.__enter__()

    def close(self) -> None:
        super().close()
        self.kit.__exit__(None, None, None)


# --- resources a case may need ---------------------------------------------------------------------------------


def _queue(t: Target) -> str:
    sqs = t.client("sqs")
    url = sqs.create_queue(QueueName=t.unique(), tags=TAG)["QueueUrl"]
    t.cleanups.append(lambda: sqs.delete_queue(QueueUrl=url))
    return url


def _table(t: Target) -> str:
    ddb = t.client("dynamodb")
    name = t.unique()
    ddb.create_table(
        TableName=name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        Tags=[{"Key": k, "Value": v} for k, v in TAG.items()],
    )
    ddb.get_waiter("table_exists").wait(TableName=name)
    t.cleanups.append(lambda: ddb.delete_table(TableName=name))
    return name


def _topic(t: Target) -> str:
    sns = t.client("sns")
    arn = sns.create_topic(Name=t.unique(), Tags=[{"Key": k, "Value": v} for k, v in TAG.items()])["TopicArn"]
    t.cleanups.append(lambda: sns.delete_topic(TopicArn=arn))
    return arn


def _fifo_queue(t: Target) -> str:
    sqs = t.client("sqs")
    url = sqs.create_queue(
        QueueName=t.unique() + ".fifo", Attributes={"FifoQueue": "true", "ContentBasedDeduplication": "false"}, tags=TAG
    )["QueueUrl"]
    t.cleanups.append(lambda: sqs.delete_queue(QueueUrl=url))
    return url


def _gsi_table(t: Target) -> str:
    ddb = t.client("dynamodb")
    name = t.unique()
    ddb.create_table(
        TableName=name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "owner", "AttributeType": "S"},
        ],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "by_owner",
                "KeySchema": [{"AttributeName": "owner", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        Tags=[{"Key": k, "Value": v} for k, v in TAG.items()],
    )
    ddb.get_waiter("table_exists").wait(TableName=name)
    t.cleanups.append(lambda: ddb.delete_table(TableName=name))
    return name


def _bucket(t: Target) -> str:
    s3 = t.client("s3")
    name = t.unique()
    s3.create_bucket(Bucket=name)
    s3.put_bucket_tagging(Bucket=name, Tagging={"TagSet": [{"Key": k, "Value": v} for k, v in TAG.items()]})

    def drop() -> None:
        for up in s3.list_multipart_uploads(Bucket=name).get("Uploads", []):
            s3.abort_multipart_upload(Bucket=name, Key=up["Key"], UploadId=up["UploadId"])
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=name):
            for o in page.get("Contents", []):
                s3.delete_object(Bucket=name, Key=o["Key"])
        s3.delete_bucket(Bucket=name)

    t.cleanups.append(drop)
    return name


@dataclass
class TopicQueue:
    """A topic with a queue subscribed to it (the queue's policy lets the topic send)."""

    topic: str
    queue: str
    subscription: str = ""


def _topic_queue(t: Target) -> TopicQueue:
    sns, sqs = t.client("sns"), t.client("sqs")
    topic = _topic(t)
    queue = _queue(t)
    arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "sns.amazonaws.com"},
                "Action": "sqs:SendMessage",
                "Resource": arn,
                "Condition": {"ArnEquals": {"aws:SourceArn": topic}},
            }
        ],
    }
    sqs.set_queue_attributes(QueueUrl=queue, Attributes={"Policy": json.dumps(policy)})
    sub = sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=arn, ReturnSubscriptionArn=True)["SubscriptionArn"]
    return TopicQueue(topic, queue, sub)


def _queue_with_dead_letter(t: Target) -> TopicQueue:
    """`topic` holds the dead-letter queue's URL, `queue` the main queue's (redrive after 2 receives, 1 s)."""
    sqs = t.client("sqs")
    dlq = _queue(t)
    arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    main = sqs.create_queue(
        QueueName=t.unique(),
        Attributes={
            "VisibilityTimeout": "1",
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": "2"}),
        },
        tags=TAG,
    )["QueueUrl"]
    t.cleanups.append(lambda: sqs.delete_queue(QueueUrl=main))
    return TopicQueue(topic=dlq, queue=main)


RESOURCES: dict[str, tuple[Callable[[Target], Any], str]] = {
    "queue": (_queue, "sqs"),
    "bucket": (_bucket, "s3"),
    "fifo_queue": (_fifo_queue, "sqs"),
    "table": (_table, "dynamodb"),
    "gsi_table": (_gsi_table, "dynamodb"),
    "topic": (_topic, "sns"),
    "topic_queue": (_topic_queue, "sns,sqs"),
    "dead_letter": (_queue_with_dead_letter, "sqs"),
}


def services_of(c: Case, extra: tuple[str, ...] = ()) -> list[str]:
    """Services moto must answer for this case: those of its resources plus those the case declares in its source."""
    found = set(extra) | {s for n in c.needs for s in RESOURCES[n][1].split(",")}
    found |= set(re.findall(r"""client\(["']([a-z0-9-]+)["']\)""", inspect.getsource(c.fn)))
    return sorted(found)


@contextlib.contextmanager
def running(c: Case, target: Target) -> Iterator[Observe]:
    obs = Observe()
    try:
        res = {n: RESOURCES[n][0](target) for n in c.needs}
        c.fn(target, obs, **res)
        yield obs
    finally:
        target.close()


def observe_case(c: Case, target: Target) -> dict[str, Any]:
    with running(c, target) as obs:
        pass
    return obs.data


# --- snapshots and known differences ---------------------------------------------------------------------------


def snapshot_path(rule: str) -> Path:
    return SNAPSHOTS / f"{rule}.json"


def write_snapshot(c: Case, observed: dict[str, Any]) -> Path:
    import boto3
    import botocore

    doc = {
        "rule": c.rule,
        "source": c.source,
        "header": {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "region": REGION,
            "botocore": botocore.__version__,
            "boto3": boto3.__version__,
            "case_hash": c.hash(),
        },
        "observed": observed,
    }
    path = snapshot_path(c.rule)
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def read_snapshot(rule: str) -> dict[str, Any] | None:
    path = snapshot_path(rule)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def known_differences() -> list[dict[str, Any]]:
    return json.loads(KNOWN.read_text(encoding="utf-8")) if KNOWN.exists() else []


def differences(c: Case, snapshot: dict[str, Any], seen: dict[str, Any]) -> list[str]:
    """What the target saw that AWS did not: one line per differing observation."""
    out = []
    for name in sorted(set(snapshot) | set(seen)):
        want, got = snapshot.get(name), seen.get(name)
        if isinstance(want, dict) and isinstance(got, dict) and not c.strict_message:
            want, got = ({k: v for k, v in d.items() if k != "message"} for d in (want, got))
        if want != got:
            out.append(f"{name}: AWS {json.dumps(want, sort_keys=True)} / target {json.dumps(got, sort_keys=True)}")
    return out
