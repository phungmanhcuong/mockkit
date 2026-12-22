"""Stub mode (`mockkit-stub`): the case body against mockkit without moto, answered by stubs.

A stub answers what somebody wrote into it, so comparing its answer with AWS proves nothing. What can be compared is
what mockkit adds or refuses by itself: the limits layer, the HTTP status of an error stub that names only the code,
the status of a success, fields AWS always sends, the Region rule. `PLANS` says per rule which observations those are
(`own`) and which stubs the body gets. Two rules keep this honest:

* a stub is written from the request ("the call succeeds"), or takes from the AWS snapshot only what `own` leaves out;
* test_stub_mode.py changes every `own` value in the snapshot and runs again: if the comparison still says "equal",
  the value came from the snapshot through the stub, and the test fails.

Where the rule itself needs state (a second receive, a condition on a stored item) the stub is the answer:
`not-applicable.json` says so. Such a rule may still have a plan for the one thing mockkit derives, the status."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .framework import REGION, STUB, Case, Observe, Target, dummy_credentials, services_of
from .resources import Function

Observed = dict[str, Any]
Stub = dict[str, Any]


@dataclass
class Plan:
    own: tuple[str, ...]  # an observation, or one key of one: what mockkit decided, not the stub
    stubs: Callable[[Observed], list[Stub]] = lambda aws: []


PLANS: dict[str, Plan] = {}


def ok(target: str, response: dict[str, Any] | None = None, **more: Any) -> Stub:
    """The call succeeds, whatever it asks for: what a test author writes first."""
    service, operation = target.split(".")
    return {"service": service, "operation": operation, "response": response or {}, **more}


def error(target: str, code: str, **more: Any) -> Stub:
    """An error stub with the code alone: the status is mockkit's to derive."""
    service, operation = target.split(".")
    extra = more.pop("error", {})
    return {"service": service, "operation": operation, "error": {"code": code, **extra}, **more}


def _limit(rule: str, call: str, passes: str, refused: str, *more: str) -> None:
    """At the limit the stub answers, one over the limits layer refuses, although a stub says the call succeeds."""
    PLANS[rule] = Plan((f"{passes}.outcome", f"{passes}.status", refused, *more), lambda aws: [ok(call)])


_limit("dynamodb.batch-get.max-100", "dynamodb.BatchGetItem", "get_100", "get_101", "get_100.keys")
_limit("dynamodb.batch-write.max-25", "dynamodb.BatchWriteItem", "write_25", "write_26", "write_25.keys")
_limit("dynamodb.transact-write.max-100", "dynamodb.TransactWriteItems", "write_100", "write_101")
_limit("dynamodb.item.max-400kb", "dynamodb.PutItem", "at_limit", "one_over")
_limit("events.put-events.max-10", "events.PutEvents", "put_10", "put_11")
_limit("sns.publish.max-bytes", "sns.Publish", "at_limit", "one_over")
_limit("sns.publish-batch.max-10", "sns.PublishBatch", "batch_of_10", "batch_of_11")
_limit("sqs.batch.max-entries", "sqs.SendMessageBatch", "batch_of_10", "batch_of_11")
_limit("sqs.message.max-bytes", "sqs.SendMessage", "at_limit", "one_over")
_limit("sqs.receive.max-number", "sqs.ReceiveMessage", "receive_10", "receive_11")
_limit("sqs.delay.max-900", "sqs.SendMessage", "delay_900", "delay_901")
PLANS["sqs.receive.wait-max-20"] = Plan(("wait_21",), lambda aws: [ok("sqs.ReceiveMessage")])

# the request alone is wrong: AWS refuses it whatever is stored, so mockkit could too
PLANS["dynamodb.batch-write.duplicate-key"] = Plan(("duplicate",), lambda aws: [ok("dynamodb.BatchWriteItem")])
PLANS["dynamodb.empty-set.refused"] = Plan(("empty_ss",), lambda aws: [ok("dynamodb.PutItem")])
PLANS["events.put-events.malformed-detail"] = Plan(
    ("failed_entry_count", "error_codes", "ids_present"),
    lambda aws: [ok("events.PutEvents", {"FailedEntryCount": 0, "Entries": [{"EventId": "e-1"}, {"EventId": "e-2"}]})],
)

# a resource of us-east-1 asked for from us-west-2
PLANS["dynamodb.region.other-region-client"] = Plan(
    ("other_region",), lambda aws: [ok("dynamodb.GetItem", region=REGION)]
)
PLANS["sqs.region.other-region-client"] = Plan(
    ("same_region.outcome", "same_region.status", "other_region", "other_region_send"),
    lambda aws: [ok("sqs.GetQueueAttributes", region=REGION), ok("sqs.SendMessage", region=REGION)],
)

# the status of an answer whose stub does not name one
PLANS["s3.delete-object.missing-key-succeeds"] = Plan(
    ("delete.outcome", "delete.status"), lambda aws: [ok("s3.DeleteObject")]
)
PLANS["s3.get-object.missing-key"] = Plan(
    ("get.status", "head.status"),
    lambda aws: [error("s3.GetObject", aws["get"]["code"]), error("s3.HeadObject", aws["head"]["code"])],
)
PLANS["s3.multipart.part-too-small"] = Plan(
    ("complete.status",),
    lambda aws: [
        ok("s3.CreateMultipartUpload", {"UploadId": "u-1"}),
        ok("s3.UploadPart", {"ETag": '"e"'}),
        error("s3.CompleteMultipartUpload", aws["complete"]["code"], error={"unmodeled": True}),
    ],
)
# the name the service model has for this error, as mockkit wants it: is the code the caller sees the one AWS sends?
PLANS["sqs.queue.missing"] = Plan(("get_url",), lambda aws: [error("sqs.GetQueueUrl", "QueueDoesNotExist")])
PLANS["dynamodb.index.consistent-read-refused"] = Plan(
    ("consistent.status",),
    lambda aws: [
        error("dynamodb.Query", aws["consistent"]["code"], match={"ConsistentRead": True}),
        ok("dynamodb.Query"),
    ],
)
PLANS["dynamodb.condition-failed.return-values"] = Plan(
    ("status",),
    lambda aws: [
        error("dynamodb.PutItem", aws["error_code"], match={"ConditionExpression": {"$exists": True}}),
        ok("dynamodb.PutItem"),
    ],
)

# Lambda: the probe function answers through `kit.answer`; the envelope around its answer is mockkit's
PLANS["lambda.invoke.sync-max-6mb"] = Plan(
    ("six_million.status", "six_mib.status", "six_mib_and_one.outcome", "six_mib_and_one.status")
)
PLANS["lambda.invoke.async-max-1mb"] = Plan(
    ("one_million.status", "one_mib.status", "one_mib_and_one.outcome", "one_mib_and_one.status")
)
PLANS["lambda.invoke.function-error-is-200"] = Plan(
    ("status", "function_error", "error_type", "error_message", "error_keys")
)
PLANS["lambda.invoke.event-is-202"] = Plan(("status", "payload_bytes", "function_error"))
PLANS["lambda.invoke.dry-run-is-204"] = Plan(("status", "payload_bytes"))


class StubObserve(Observe):
    """A call mockkit has no stub for fails the test; here it is something to see."""

    def __init__(self, kit: Any) -> None:
        super().__init__()
        self.kit = kit

    def call(self, name: str, fn: Callable[[], Any]) -> Any:
        from mockkit import MockError

        try:
            return super().call(name, fn)
        except MockError as e:
            self.data[name] = {"outcome": "fails the test", "message": str(e).splitlines()[0]}
            self.kit.aws.errors.clear()  # seen: not an error of this run
            return None


class StubTarget(Target):
    """mockkit with stubs only. The resources a case needs are names: nothing holds them."""

    name = STUB

    def __init__(self, c: Case, aws: Observed) -> None:
        super().__init__()
        from mockkit import Kit

        dummy_credentials()
        self.kit = Kit(settle=0, strict=False)
        self.kit.load_doc({"aws": PLANS[c.rule].stubs(aws)}, name=f"stubs of {c.rule}")
        if "lambda" in services_of(c):
            self.kit.answer("lambda.Invoke", self._invoke)
        self.kit.__enter__()

    @staticmethod
    def _invoke(request: dict[str, Any]) -> dict[str, Any]:
        from .functions import probe

        return {"StatusCode": 200, "Payload": probe.handler(request["Payload"], None)}

    def observer(self) -> Observe:
        return StubObserve(self.kit)

    def resource(self, need: str) -> Any:
        name = self.unique()
        return {
            "queue": f"https://sqs.{REGION}.amazonaws.com/123456789012/{name}",
            "topic": f"arn:aws:sns:{REGION}:123456789012:{name}",
            "table": name,
            "gsi_table": name,
            "bucket": name,
            "function": Function(name),
        }[need]

    def close(self) -> None:
        super().close()
        self.kit.__exit__(None, None, None)
