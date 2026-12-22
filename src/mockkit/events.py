"""What AWS hands to a Lambda function for a message the code sent: SQS, SNS, EventBridge and S3 events built from the
recorded call. Field names and types follow AWS's documentation and the sample events of AWS SAM CLI (see tests)."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

from .clock import Clock

ACCOUNT = "123456789012"
TIME = "1970-01-01T00:00:00.000Z"


@dataclass(eq=False)
class Message:
    """One message on its way. `source` is "sqs:pack", "sns:orders", "events:default/OrderPlaced", "s3:bucket/key" or
    "lambda:function"."""

    source: str
    event: dict
    preview: str
    producer: str = ""
    receives: int = field(default=0)
    group: int = 0  # the same for every consumer of one message; a later message has a higher number
    visible_at: float = 0.0  # clock seconds: a delayed or returned message is not delivered before this
    delay: int | None = None  # DelaySeconds of the request; None: the queue's own applies
    history: list = field(default_factory=list)  # one line per failed receive (the poller reports it)
    first_receive: int | None = None  # clock milliseconds
    receipt: str = ""  # the handle of the latest receive, when moto gave one or the poller made one
    trail: tuple = ()  # the consumers this message's chain went through (a flow that sends itself messages)
    deleted: bool = False  # the handler called DeleteMessage itself
    tries: int = 0  # an asynchronous invocation: the tries that failed already
    request: int = 0  # its request number, the same for every try
    backoff: bool = False  # the handler called ChangeMessageVisibility: `visible_at` is its choice

    @property
    def record(self) -> dict:
        """The SQS record of a message from a queue; an empty dict for another source."""
        records = self.event.get("Records", []) if self.source.startswith("sqs:") else []
        return records[0] if records else {}

    @property
    def fifo_group(self) -> str | None:
        """The MessageGroupId on a FIFO queue; None on a standard queue, where a group id promises no order."""
        fifo_queue = self.record and self.source.endswith(".fifo")
        return self.record["attributes"].get("MessageGroupId", "") if fifo_queue else None

    def deliver(self, now_ms: int = 0) -> dict:
        """The event for the next delivery; SQS counts deliveries in ApproximateReceiveCount and dates the first one."""
        self.receives += 1
        if self.first_receive is None:
            self.first_receive = max(now_ms, 1)
        event: dict = json.loads(json.dumps(self.event))
        for r in event["Records"] if self.record else []:
            r["attributes"]["ApproximateReceiveCount"] = str(self.receives)
            r["receiptHandle"] = self.receipt or f"mockkit-receipt-{self.receives}"
            r["attributes"]["ApproximateFirstReceiveTimestamp"] = str(self.first_receive)
        return event


def _b64(v: Any) -> str:
    return base64.b64encode(v if isinstance(v, bytes) else str(v).encode()).decode()


SEQUENCE_BASE = (
    18849496460467696128  # the SequenceNumber of the sample event in the Lambda guide ("Using Lambda with SQS")
)


def _sqs(queue_url: str, body: str, attrs: dict, message_id: str, region: str, extra: dict, clock: Clock) -> Message:
    parts = queue_url.rstrip("/").split("/")
    name, account = parts[-1], parts[-2] if len(parts) > 1 and parts[-2].isdigit() else ACCOUNT
    out_attrs = {}
    for k, a in attrs.items():
        kind = {"stringListValues": [], "binaryListValues": [], "dataType": a["DataType"]}
        if "BinaryValue" in a:
            out_attrs[k] = {"binaryValue": _b64(a["BinaryValue"]), **kind}
        else:
            out_attrs[k] = {"stringValue": a.get("StringValue", ""), **kind}
    system = {
        "ApproximateReceiveCount": "1",
        "SentTimestamp": str(clock.millis()),
        "SenderId": ACCOUNT,
        "ApproximateFirstReceiveTimestamp": "1",
    }
    for k in ("MessageGroupId", "MessageDeduplicationId"):
        if k in extra:
            system[k] = extra[k]
    if name.endswith(".fifo"):
        # sent without an id and accepted: the queue has ContentBasedDeduplication, which hashes the body
        # (https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html)
        system.setdefault("MessageDeduplicationId", hashlib.sha256(body.encode()).hexdigest())
        system["SequenceNumber"] = str(SEQUENCE_BASE + clock.sequence())
    record = {
        "messageId": message_id,
        "receiptHandle": "mockkit-receipt-1",
        "body": body,
        "attributes": system,
        "messageAttributes": out_attrs,
        "md5OfBody": hashlib.md5(body.encode(), usedforsecurity=False).hexdigest(),
        "eventSource": "aws:sqs",
        "eventSourceARN": f"arn:aws:sqs:{region}:{account}:{name}",
        "awsRegion": region,
    }
    delay = extra.get("DelaySeconds")
    at = clock.timestamp() + (delay or 0)
    return Message(f"sqs:{name}", {"Records": [record]}, body, visible_at=at, delay=delay)


def to_queue(
    name: str, body: str, attributes: dict[str, tuple[str, str]], n: int, region: str, clock: Clock
) -> Message:
    """A message Lambda itself sends to a queue; `attributes` are name: (type, text)."""
    attrs = {k: {"DataType": kind, "StringValue": text} for k, (kind, text) in attributes.items()}
    url = f"https://sqs.{region}.amazonaws.com/{ACCOUNT}/{name}"
    return _sqs(url, body, attrs, f"00000000-0000-4000-9000-{n:012d}", region, {}, clock)


def _function(p: dict) -> Message | None:
    """`Invoke` with InvocationType "Event": the payload is the event. FunctionName is a name, a partial or a full ARN,
    each with or without a version (https://docs.aws.amazon.com/lambda/latest/api/API_Invoke.html)."""
    name = p["FunctionName"].rpartition(":function:")[2].partition(":")[0]
    body = p.get("Payload") or b"{}"
    text = body.decode() if isinstance(body, (bytes, bytearray)) else str(body)
    try:
        return Message(f"lambda:{name}", json.loads(text), text)
    except ValueError:  # AWS refuses a payload that is not JSON
        return None


def _sns(p: dict, message_id: str, region: str, clock: Clock) -> Message | None:
    topic = p.get("TopicArn") or p.get("TargetArn")
    if not topic:  # an SMS, not a topic
        return None
    text = p["Message"]
    if p.get("MessageStructure") == "json":  # one text per protocol
        per = json.loads(text)
        text = per.get("lambda", per.get("default", ""))
    attrs = {
        k: {"Type": a["DataType"], "Value": _b64(a["BinaryValue"]) if "BinaryValue" in a else a.get("StringValue", "")}
        for k, a in p.get("MessageAttributes", {}).items()
    }
    sns = {
        "Type": "Notification",
        "MessageId": message_id,
        "TopicArn": topic,
        "Subject": p.get("Subject"),
        "Message": text,
        "Timestamp": clock.iso(),
        "SignatureVersion": "1",
        "Signature": "EXAMPLE",
        "SigningCertUrl": "EXAMPLE",
        "UnsubscribeUrl": "EXAMPLE",
        "MessageAttributes": attrs,
    }
    record = {"EventSource": "aws:sns", "EventVersion": "1.0", "EventSubscriptionArn": f"{topic}:mockkit", "Sns": sns}
    return Message(f"sns:{topic.rsplit(':', 1)[-1]}", {"Records": [record]}, text)


def _bus(entry: dict, event_id: str, region: str, clock: Clock) -> Message:
    bus = entry.get("EventBusName", "default").rsplit("/", 1)[-1]
    event = {
        "version": "0",
        "id": event_id,
        "detail-type": entry["DetailType"],
        "source": entry["Source"],
        "account": ACCOUNT,
        "time": clock.iso(millis=False),
        "region": region,
        "resources": list(entry.get("Resources", [])),
        "detail": json.loads(entry["Detail"]),  # sent as text, delivered as an object
    }
    return Message(f"events:{bus}/{entry['DetailType']}", event, entry["Detail"])


SEQUENCER_BASE = int("0A1B2C3D4E5F678901", 16)


def _s3(p: dict, etag: str, region: str, clock: Clock) -> Message:
    body = p.get("Body", b"")
    data = bytes(body) if isinstance(body, (bytes, bytearray, memoryview)) else str(body).encode()
    obj = {
        "key": quote_plus(p["Key"], safe="/"),  # S3 sends the key URL-encoded, a space as "+"
        "size": len(data),
        "eTag": etag or hashlib.md5(data, usedforsecurity=False).hexdigest(),
        "sequencer": f"{SEQUENCER_BASE + clock.sequence():018X}",  # rises with every event of the test
    }
    bucket = {
        "name": p["Bucket"],
        "ownerIdentity": {"principalId": "EXAMPLE"},
        "arn": f"arn:aws:s3:::{p['Bucket']}",
    }
    record = {
        "eventVersion": "2.0",
        "eventSource": "aws:s3",
        "awsRegion": region,
        "eventTime": clock.iso(),
        "eventName": "ObjectCreated:Put",
        "userIdentity": {"principalId": "EXAMPLE"},
        "requestParameters": {"sourceIPAddress": "127.0.0.1"},
        "responseElements": {"x-amz-request-id": "EXAMPLE", "x-amz-id-2": "EXAMPLE"},
        "s3": {"s3SchemaVersion": "1.0", "configurationId": "mockkit", "bucket": bucket, "object": obj},
    }
    return Message(f"s3:{p['Bucket']}/{p['Key']}", {"Records": [record]}, f"{p['Bucket']}/{p['Key']}")


def sent(service: str, operation: str, p: dict, answer: dict, region: str, clock: Clock | None = None) -> list[Message]:
    """The messages a successful call put on its way; an empty list for any other call. Times come from `clock`."""
    clock = clock or Clock()
    call = (service, operation)
    if call == ("sqs", "SendMessage"):
        mid = answer.get("MessageId", "mockkit")
        return [_sqs(p["QueueUrl"], p["MessageBody"], p.get("MessageAttributes", {}), mid, region, p, clock)]
    if call == ("sqs", "SendMessageBatch"):  # one call can succeed for some messages and fail for others
        failed = {f["Id"] for f in answer.get("Failed", [])}
        ids = {s["Id"]: s.get("MessageId") for s in answer.get("Successful", [])}
        return [
            _sqs(
                p["QueueUrl"],
                e["MessageBody"],
                e.get("MessageAttributes", {}),
                ids.get(e["Id"]) or e["Id"],
                region,
                e,
                clock,
            )
            for e in p["Entries"]
            if e["Id"] not in failed
        ]
    if call == ("sns", "Publish"):
        one = _sns(p, answer.get("MessageId", "mockkit"), region, clock)
        return [one] if one else []
    if call == ("events", "PutEvents"):
        results = answer.get("Entries", [])
        failed_at = {i for i, r in enumerate(results) if r.get("ErrorCode")}
        event_ids = [r.get("EventId") for r in results] + [None] * len(p["Entries"])
        return [
            _bus(e, event_ids[i] or f"mockkit-{i}", region, clock)
            for i, e in enumerate(p["Entries"])
            if i not in failed_at
        ]
    if call == ("lambda", "Invoke"):
        started = _function(p) if p.get("InvocationType") == "Event" else None
        return [started] if started else []
    if call == ("s3", "PutObject"):
        return [_s3(p, str(answer.get("ETag", "")).strip('"'), region, clock)]
    if service in ("dynamodb", "kinesis"):  # stream records
        from . import sources

        return sources.stream_messages(service, operation, p, answer, region, clock)
    return []


def listens(wanted: str, source: str) -> bool:
    """Does a consumer registered for `wanted` get a message from `source`? "pack" means "sqs:pack"; "events:default"
    and "s3:bucket" also take everything under them; "s3:bucket/in/" takes keys that start with in/."""
    wanted = wanted if ":" in wanted else f"sqs:{wanted}"
    if wanted == source:
        return True
    kind, _, rest = wanted.partition(":")
    if kind == "events":
        return "/" not in rest and source.startswith(f"{wanted}/")
    return kind == "s3" and source.startswith(wanted if "/" in rest else f"{wanted}/")
