"""One case body, five targets (roadmap 2.1, design 04).

A case is a plain function `fn(target, observe)` registered with `@case(rule=..., needs=[...])`. It runs

* against real AWS (`aws`): `python -m conformance.record`, which writes `snapshots/aws/<rule>.json`;
* against mockkit, `pytest conformance`: with moto (`mockkit-moto`), with the simulators instead of moto
  (`mockkit-simulators`), with stubs and no state (`mockkit-stub`, see stub_mode.py) and through `story.on` consumers
  (`mockkit-flow`, see flow_mode.py). What the case observed is compared with the stored AWS snapshot; any difference
  that `known-differences.json` does not list fails.

A rule a mode cannot show is listed with its reason in `not-applicable.json`; a case nobody recorded on AWS yet in
`waiting-for-aws.json`. Nothing is unverified in silence.

The AWS side needs credentials and is never run by the test suite. Nothing here imports mockkit until a mockkit
target is made, so the recording script runs with boto3 alone."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
import re
import types
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
SNAPSHOTS = HERE / "snapshots" / "aws"
KNOWN = HERE / "known-differences.json"
OTHER_MESSAGES = HERE / "other-messages.json"
NOT_APPLICABLE = HERE / "not-applicable.json"
WAITING = HERE / "waiting-for-aws.json"
NO_REQUEST_IDS = HERE / "no-request-ids.json"
NOT_OBSERVED = HERE / "documented-not-observed.json"
FUNCTIONS = HERE / "functions"
MOTO, STUB, FLOW, SIMULATORS = MODES = ("mockkit-moto", "mockkit-stub", "mockkit-flow", "mockkit-simulators")
REGION = "us-east-1"
TAG = {"mockkit-conformance": "1"}
ROLE = "CONFORMANCE_FUNCTION_ROLE_ARN"  # the environment variable with the execution role of the test function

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

    def setup_hash(self) -> str:
        """Changes when what the body stands on changes: its set-up (`needs`), the helper functions either of them
        calls, and the code of the deployed function. `hash()` cannot cover these without making the first 36
        snapshots stale, so new snapshots carry both."""
        found: dict[str, str] = {}
        for fn in (self.fn, *(RESOURCES[n][0] for n in self.needs)):
            _sources(fn, found)
        found.pop(self.fn.__qualname__, None)
        if any("lambda" in RESOURCES[n][1].split(",") for n in self.needs):
            found["functions"] = "".join(p.read_text(encoding="utf-8") for p in sorted(FUNCTIONS.glob("*.py")))
        text = json.dumps(found, sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()[:12]


def _sources(fn: Any, found: dict[str, str]) -> None:
    """The source of `fn` and of every function of this package it calls by name."""
    if fn.__qualname__ in found:
        return
    found[fn.__qualname__] = inspect.getsource(fn)
    codes = [fn.__code__]
    for code in codes:
        codes += [k for k in code.co_consts if isinstance(k, types.CodeType)]
        for name in code.co_names:
            other = fn.__globals__.get(name)
            if isinstance(other, types.FunctionType) and other.__module__.startswith("conformance."):
                _sources(other, found)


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
        self.phase = "set-up"  # then "case", then "clean-up"

    def client(self, service: str, region: str = REGION) -> Any:
        import boto3
        from botocore.config import Config

        return boto3.client(service, region_name=region, config=Config(retries={"total_max_attempts": 1}))

    def unique(self) -> str:
        return "conf-" + uuid.uuid4().hex[:8]

    def resource(self, need: str) -> Any:
        """What a case gets for one of its `needs`; stub and flow mode have their own idea of some."""
        return RESOURCES[need][0](self)

    def propagate(self, seconds: float) -> None:
        """Wait until AWS applies a changed configuration (a rule, a notification). Local targets apply it at once."""

    def observer(self) -> Observe:
        return Observe()

    def close(self) -> None:
        self.phase = "clean-up"
        for fn in reversed(self.cleanups):
            with contextlib.suppress(Exception):
                fn()
        self.cleanups.clear()


class AwsTarget(Target):
    """Real AWS. Keeps the request id AWS gave each call: the owner can look it up (AWS-SETUP.md)."""

    name = "aws"

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[dict[str, str]] = []

    def client(self, service: str, region: str = REGION) -> Any:
        client = super().client(service, region)

        def keep(parsed: dict, model: Any, **_: Any) -> None:
            meta = parsed.get("ResponseMetadata", {})
            row = {"phase": self.phase, "call": f"{service}.{model.name}", "region": region}
            row["request_id"] = meta.get("RequestId", "")
            if meta.get("HostId"):  # S3: x-amz-id-2
                row["host_id"] = meta["HostId"]
            self.requests.append(row)

        client.meta.events.register_last("after-call.*.*", keep, unique_id="conformance-request-ids")
        return client

    def propagate(self, seconds: float) -> None:
        import time

        time.sleep(seconds)


def dummy_credentials() -> None:
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        os.environ.setdefault(k, "testing")


class MotoTarget(Target):
    """mockkit with moto answering every service the case names: no stubs, state kept by moto."""

    name = "mockkit-moto"

    def __init__(self, services: list[str]) -> None:
        super().__init__()
        dummy_credentials()
        self.kit = self.make(services)
        self.kit.__enter__()

    def make(self, services: list[str]) -> Any:
        from mockkit import Kit

        return Kit(moto=services, settle=0, strict=False)

    def close(self) -> None:
        super().close()
        self.kit.__exit__(None, None, None)


class SimulatorsTarget(MotoTarget):
    """mockkit with the service simulators answering, and moto for none of the services (docs/simulators.md)."""

    name = "mockkit-simulators"

    def make(self, services: list[str]) -> Any:
        from mockkit import Kit

        return Kit(simulators=services, settle=0, strict=False)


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
def running(c: Case, target: Target, body: Callable[..., None] | None = None) -> Iterator[Observe]:
    obs = target.observer()
    try:
        res = {n: target.resource(n) for n in c.needs}
        target.phase = "case"
        (body or c.fn)(target, obs, **res)
        yield obs
    finally:
        target.close()


def observe_case(c: Case, target: Target, body: Callable[..., None] | None = None) -> dict[str, Any]:
    """What the case saw on this target. `body` stands in for the case's own body where a mode needs another way to
    see the same facts (flow_mode.py); it must give the same observations."""
    with running(c, target, body) as obs:
        pass
    seen: dict[str, Any] = json.loads(json.dumps(obs.data))  # as a snapshot holds it
    return seen


# --- snapshots and known differences ---------------------------------------------------------------------------


def snapshot_path(rule: str) -> Path:
    return SNAPSHOTS / f"{rule}.json"


def recorded_by() -> dict[str, Any]:
    """Who recorded: the workflow, with the run a reader can open, or a person by hand (no name is kept)."""
    env = os.environ
    if env.get("GITHUB_ACTIONS") != "true" or not env.get("GITHUB_RUN_ID"):
        return {"recorded_by": "by-hand"}
    run = f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{env.get('GITHUB_REPOSITORY')}/actions/runs"
    return {
        "recorded_by": "workflow",
        "run": {
            "id": env["GITHUB_RUN_ID"],
            "attempt": env.get("GITHUB_RUN_ATTEMPT", "1"),
            "workflow": env.get("GITHUB_WORKFLOW_REF", ""),
            "commit": env.get("GITHUB_SHA", ""),
            "url": f"{run}/{env['GITHUB_RUN_ID']}",
        },
    }


def write_snapshot(c: Case, observed: dict[str, Any], requests: list[dict[str, str]]) -> Path:
    """`requests`: what AwsTarget kept. A snapshot without them is refused here and by the provenance test."""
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
            "setup_hash": c.setup_hash(),
            **recorded_by(),
            "requests": requests,
        },
        "observed": observed,
    }
    problems = provenance_problems(doc)
    if problems:
        raise ValueError(f"not written: {'; '.join(problems)}")
    path = snapshot_path(c.rule)
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    # it has a snapshot with request ids now: both lists can only get shorter
    for file in (WAITING, NO_REQUEST_IDS):
        rows = _rows(file)
        left = [r for r in rows if r["rule"] != c.rule]
        if left != rows:
            file.write_text(json.dumps(left, indent=2) + "\n", encoding="utf-8")
    return path


def read_snapshot(rule: str) -> dict[str, Any] | None:
    path = snapshot_path(rule)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def file_hash(path: Path) -> str:
    """Of the text, so a checkout with other line ends gives the same."""
    return hashlib.sha256(path.read_text(encoding="utf-8").encode()).hexdigest()


def provenance_problems(doc: dict[str, Any]) -> list[str]:
    """What is missing for a reader to check with AWS and GitHub that this snapshot was recorded there."""
    head, problems = doc["header"], []
    requests = head.get("requests") or []
    if not any(r.get("phase") == "case" for r in requests):
        problems.append("no request id of a call the case made")
    for r in requests:
        if len(str(r.get("request_id", ""))) < 12 or not r.get("call") or not r.get("region"):
            problems.append(f"a request without its id, call or Region: {r}")
    ids = [r.get("request_id") for r in requests]
    if len(set(ids)) != len(ids):
        problems.append("the same request id twice")
    if head.get("recorded_by") not in ("workflow", "by-hand"):
        problems.append("`recorded_by` must be workflow or by-hand")
    if head.get("recorded_by") == "workflow":
        run = head.get("run", {})
        if not str(run.get("id", "")).isdigit() or not str(run.get("url", "")).endswith(f"/actions/runs/{run['id']}"):
            problems.append("recorded by the workflow, but the run id or url is missing")
    if not head.get("setup_hash"):
        problems.append("no setup_hash")
    return problems


# --- the data files --------------------------------------------------------------------------------------------


def _rows(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def known_differences(rule: str | None = None, target: str | None = None) -> list[dict[str, Any]]:
    return [k for k in _rows(KNOWN) if rule in (None, k["rule"]) and target in (None, k["target"])]


def other_messages(rule: str | None = None, target: str | None = None) -> list[dict[str, Any]]:
    """Errors with AWS's code and status and another text. They fail nothing; the page says so next to "equal"."""
    return [k for k in _rows(OTHER_MESSAGES) if rule in (None, k["rule"]) and target in (None, k["target"])]


def not_applicable(rule: str, target: str) -> str | None:
    """Why this mode cannot show the rule, or None."""
    return next((g["reason"] for g in _rows(NOT_APPLICABLE) if g["target"] == target and rule in g["rules"]), None)


def waiting() -> dict[str, dict[str, Any]]:
    """Cases with no AWS snapshot yet, by rule."""
    return {r["rule"]: r for r in _rows(WAITING)}


def no_request_ids() -> dict[str, str]:
    """The snapshots recorded before request ids were kept: rule -> hash of the file. The list can only shrink: a
    file that changed in any way needs request ids."""
    return {r["rule"]: r["sha256"] for r in _rows(NO_REQUEST_IDS)}


def documented_not_observed() -> list[dict[str, Any]]:
    return _rows(NOT_OBSERVED)


def verdict(rule: str, target: str) -> str:
    """equal | differs | n.a. | waiting, from the data files. The compare run keeps them true: it fails when a rule
    called equal differs and when a listed difference is gone or has changed."""
    if known_differences(rule, target):
        return "differs"
    if not_applicable(rule, target):
        return "n.a."
    return "waiting" if rule in waiting() else "equal"


# --- comparing --------------------------------------------------------------------------------------------------


def _at(data: dict[str, Any], path: str) -> Any:
    """`batch_of_11` or `batch_of_11.status`."""
    name, _, key = path.partition(".")
    value = data.get(name)
    return value.get(key) if key and isinstance(value, dict) else value


def compare(
    c: Case, snapshot: dict[str, Any], seen: dict[str, Any], only: tuple[str, ...] | None = None
) -> dict[str, tuple[Any, Any]]:
    """The observations that differ: name -> (what AWS showed, what the target showed). `only` names the observations
    (or one key of one) that are mockkit's own work in stub mode."""
    out = {}
    for name in sorted(set(snapshot) | set(seen)) if only is None else only:
        want, got = _at(snapshot, name), _at(seen, name)
        if not c.strict_message:
            want, got = (
                {k: v for k, v in d.items() if k != "message"} if isinstance(d, dict) else d for d in (want, got)
            )
        if want != got:
            out[name] = (want, got)
    return out


def message_differences(
    snapshot: dict[str, Any], seen: dict[str, Any], only: tuple[str, ...] | None = None
) -> dict[str, tuple[str, str]]:
    """Errors on both sides whose texts (after the transformers) are not the same: name -> (AWS's, the target's).
    `compare` leaves texts out, so that a word does not hide whether the behaviour is AWS's. In stub mode the text is
    mockkit's own only where the whole observation is."""
    out = {}
    for name in sorted(set(snapshot) & set(seen)) if only is None else only:
        want, got = snapshot.get(name), seen.get(name)
        if not isinstance(want, dict) or not isinstance(got, dict) or want.get("outcome") != "error":
            continue
        if got.get("outcome") == "error" and want.get("message") != got.get("message"):
            out[name] = (want.get("message", ""), got.get("message", ""))
    return out


def differences(
    c: Case, snapshot: dict[str, Any], seen: dict[str, Any], only: tuple[str, ...] | None = None
) -> list[str]:
    """What the target saw that AWS did not: one line per differing observation."""
    return [
        f"{name}: AWS {json.dumps(want, sort_keys=True)} / target {json.dumps(got, sort_keys=True)}"
        for name, (want, got) in compare(c, snapshot, seen, only).items()
    ]


def check_against_known(rule: str, target: str, found: dict[str, tuple[Any, Any]]) -> list[str]:
    """What is wrong with `known-differences.json` for this rule and mode: a difference it does not list, one it lists
    that is gone, one that is now another difference than the one it excuses."""
    known = {k["observation"]: k for k in known_differences(rule, target)}
    problems = []
    for name, (want, got) in found.items():
        shown = f"AWS {json.dumps(want, sort_keys=True)} / {target} {json.dumps(got, sort_keys=True)}"
        if name not in known:
            problems.append(f"not listed: {name}: {shown}")
        elif known[name]["sees"] != got:
            problems.append(f"another difference than the listed one: {name}: {shown}")
    problems += [f"no longer differs, remove the entry: {name}" for name in known if name not in found]
    return problems
