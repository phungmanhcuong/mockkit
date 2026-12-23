"""moto under mockkit: for the services you name, a call no stub matches is answered by moto, which keeps state.
Stubs still come first (a throttle, an error), and every other service stays strict."""

from __future__ import annotations

import functools
import json
import os
import threading
import weakref
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest import mock

from .events import ACCOUNT
from .flow import MAX_DELAY, MAX_VISIBILITY, check_seconds
from .spec import MockError

if TYPE_CHECKING:
    from .clock import Clock


def start(services: tuple[str, ...], clock: Clock | None = None) -> Any:
    """Start moto's `mock_aws`; returns the object to stop."""
    try:
        from moto import mock_aws
    except ImportError:
        raise MockError(f"moto={list(services)}: moto is not installed; install mockkit[moto]") from None
    _one_at_a_time()
    _dynamodb_limits()
    m: Any = mock_aws()
    m.start()
    if "sqs" in services and clock is not None:
        m = _Polled(m, clock)
    if "sns" in services:  # moto refuses 256 KiB whatever the topic says; mockkit.limits knows the topic's own limit
        import moto.sns.models as sns

        return _Raised(m, sns)
    return m


# DynamoDB's operations are atomic (https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/WorkingWithItems.html:
# "All these operations are atomic"), and of several conditional writes to one S3 key "the first write operation to
# finish succeeds" (https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html). moto looks first and
# writes then, so of two threads both could win. Not SQS: a long poll waits inside moto.
_ATOMIC = {"dynamodb": threading.RLock(), "s3": threading.RLock()}


def _one_at_a_time() -> None:
    """From now on moto answers one request of these services after the other, whatever thread it comes from."""
    from moto.core.botocore_stubber import BotocoreStubber

    stubber: Any = BotocoreStubber
    answer = stubber.__call__
    if getattr(answer, "mockkit", False):
        return

    @functools.wraps(answer)
    def in_turn(self: Any, event_name: str, request: Any, **kwargs: Any) -> Any:
        with _ATOMIC.get(event_name.split(".")[1]) or nullcontext():  # "before-send.dynamodb.PutItem"
            return answer(self, event_name, request, **kwargs)

    in_turn.__dict__["mockkit"] = True
    stubber.__call__ = in_turn


def _dynamodb_limits() -> None:
    """Three limits of DynamoDB that moto has otherwise, so that it refused correct code or took a wrong request:

    * an item of 409,600 bytes is taken (snapshots/aws/dynamodb.item.max-400kb.json); moto stops at 405,000;
    * TransactGetItems takes 100 items
      (https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactGetItems.html); moto stops at 25;
    * BatchWriteItem refuses two requests for one item, that is one key of one table
      (https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BatchWriteItem.html); moto compares the
      whole items, of all tables together."""
    from moto.dynamodb import responses
    from moto.dynamodb.exceptions import ItemSizeTooLarge, MockValidationException
    from moto.dynamodb.models.dynamo_type import DynamoType, LimitedSizeDict

    sized: Any = LimitedSizeDict
    handler: Any = responses.DynamoHandler
    put = sized.__setitem__
    if getattr(put, "mockkit", False):
        return
    responses.TRANSACTION_MAX_ITEMS = 100
    write = handler.batch_write_item

    @functools.wraps(write)
    def write_once_each(self: Any) -> Any:
        seen: set[str] = set()
        for name, wanted in self.body["RequestItems"].items():
            made = self.dynamodb_backend.get_table(name)
            keys = [k for k in (made.hash_key_attr, made.range_key_attr) if k]
            for request in wanted:
                item = next(iter(request.values()))
                item = item.get("Item") or item.get("Key") or {}
                one = json.dumps([made.name, [item.get(k) for k in keys]], sort_keys=True, default=str)
                if one in seen:
                    raise MockValidationException("Provided list of item keys contains duplicates")
                seen.add(one)
        self._contains_duplicates = lambda keys: False  # looked at above
        try:
            return write(self)
        finally:
            del self._contains_duplicates

    handler.batch_write_item = write_once_each

    def size(value: Any) -> int:
        return int(value.size()) if type(value) is DynamoType else len(str(value).encode("utf-8"))

    @functools.wraps(put)
    def put_or_see(self: Any, key: str, value: Any) -> None:
        try:
            put(self, key, value)
        except ItemSizeTooLarge:
            others = (x for k, v in self.items() if k != key for x in (k, v))  # moto counts the old value too
            if sum(map(size, (*others, key, value))) > 400 * 1024:
                raise
            dict.__setitem__(self, key, value)

    put_or_see.__dict__["mockkit"] = True
    sized.__setitem__ = put_or_see


# moto writes these members into every answer; AWS leaves them out (conformance/snapshots/aws). Code that reads
# `answer["Failed"]` without a look would pass with moto and raise KeyError on AWS.
_ON_REQUEST = {"ConsumedCapacity": "ReturnConsumedCapacity", "ItemCollectionMetrics": "ReturnItemCollectionMetrics"}


def leave_out(service: str, request: dict, parsed: dict) -> None:
    """What moto adds to an answer and AWS does not, taken out again."""
    if service == "dynamodb":
        for member, asked in _ON_REQUEST.items():
            if request.get(asked, "NONE") == "NONE":
                parsed.pop(member, None)
    elif service == "sqs":
        for member in ("Failed", "Successful"):
            if parsed.get(member) == []:
                del parsed[member]


class _Polled:
    """moto running with a long poll that ends while the test's time stands still (`clock.frozen()`). moto waits until
    `time.time()` has passed the end, which never comes then; here it waits as many real seconds, a second at a time."""

    def __init__(self, moto: Any, clock: Clock) -> None:
        from moto.sqs.models import SQSBackend

        real = SQSBackend.receive_message

        def receive_message(backend: Any, name: str, count: int, wait: int, *args: Any, **kwargs: Any) -> Any:
            if not clock.is_frozen:
                return real(backend, name, count, wait, *args, **kwargs)
            got = real(backend, name, count, 0, *args, **kwargs)
            for _ in range(wait):
                if got or not clock.is_frozen:
                    break
                backend.get_queue(name).wait_for_messages(1)
                got = real(backend, name, count, 0, *args, **kwargs)
            return got

        self._moto = moto
        self._patch = mock.patch.object(SQSBackend, "receive_message", receive_message)
        self._patch.start()

    def stop(self) -> None:
        self._patch.stop()
        self._moto.stop()


class _Raised:
    """moto running with SNS messages up to the most AWS takes (1 MiB)."""

    def __init__(self, moto: Any, sns: Any) -> None:
        self._moto, self._sns, self._before = moto, sns, sns.MAXIMUM_MESSAGE_LENGTH
        sns.MAXIMUM_MESSAGE_LENGTH = 1_048_576  # https://docs.aws.amazon.com/sns/latest/api/API_SetTopicAttributes.html

    def stop(self) -> None:
        self._sns.MAXIMUM_MESSAGE_LENGTH = self._before
        self._moto.stop()


def max_message_size(arn: str) -> int | None:
    """`MaximumMessageSize` of a topic moto holds; None when the topic does not set it."""
    from moto.sns.models import sns_backends

    parts = arn.split(":")
    topics = sns_backends[parts[4]][parts[3]].topics if len(parts) == 6 else {}
    size = getattr(topics.get(arn), "maximum_message_size", None)
    return int(size) if size else None


_HOOKED: weakref.WeakSet[Any] = weakref.WeakSet()
_LOCK = threading.Lock()


def attach(client: Any) -> None:
    """A client created before moto was imported has no moto hook: its call would go to real AWS. Give it the hook."""
    from moto.core.models import botocore_stubber, patch_client

    if client is None or not botocore_stubber.enabled:
        raise MockError("moto is not active, so this call would go to real AWS")
    with _LOCK:
        if client not in _HOOKED:
            patch_client(client)
            _HOOKED.add(client)


@contextmanager
def setup() -> Iterator[None]:
    """Calls that prepare a test are not part of it."""
    from .aws import SETUP

    before = getattr(SETUP, "on", False)
    SETUP.on = True
    try:
        yield
    finally:
        SETUP.on = before


def _kind(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return "B"
    return "N" if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) else "S"


def _simulated(service: str) -> bool:
    from .aws import _ACTIVE

    return any(service in m.simulators for m in _ACTIVE)


def table(
    name: str,
    items: tuple[dict, ...],
    key: str,
    sort: str | None,
    region: str | None,
    stream: bool | str = False,
    gsi: dict[str, dict[str, str]] | None = None,
    lsi: dict[str, dict[str, str]] | None = None,
    ttl: str | None = None,
) -> Any:
    import boto3

    from .aws import _decimals

    def schema(key: str, sort: str | None) -> list[dict[str, str]]:
        keys = [(key, "HASH")] + ([(sort, "RANGE")] if sort else [])
        return [{"AttributeName": k, "KeyType": kind} for k, kind in keys]

    def indexes(given: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
        all_attributes = {"ProjectionType": "ALL"}
        keys = {n: schema(i.get("key", key), i.get("sort")) for n, i in given.items()}
        return [{"IndexName": n, "KeySchema": k, "Projection": all_attributes} for n, k in keys.items()]

    for what, given, needed in (("gsi", gsi or {}, "key"), ("lsi", lsi or {}, "sort")):
        for n, i in given.items():
            if needed not in i or set(i) - {needed, "sort"}:
                example = '{"key": "status", "sort": "created"}' if what == "gsi" else '{"sort": "created"}'
                raise MockError(f"table {name!r}: {what} {n!r} must be like {example}; got {i!r}")
    more = {"GlobalSecondaryIndexes": indexes(gsi or {}), "LocalSecondaryIndexes": indexes(lsi or {})}
    used = schema(key, sort) + [k for given in more.values() for i in given for k in i["KeySchema"]]
    names = list(dict.fromkeys(k["AttributeName"] for k in used))
    first = {k: next((i[k] for i in items if k in i), "") for k in names}
    t = boto3.resource("dynamodb", region_name=region).Table(name)
    with setup():
        t.meta.client.create_table(
            TableName=name,
            KeySchema=schema(key, sort),
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": _kind(first[k])} for k in names],
            BillingMode="PAY_PER_REQUEST",
            **{k: v for k, v in more.items() if v},
        )
        for item in items:
            t.put_item(Item=_decimals(item))
        if ttl:
            how = {"Enabled": True, "AttributeName": ttl}
            t.meta.client.update_time_to_live(TableName=name, TimeToLiveSpecification=how)
        if stream:  # after the first items: they were there before the test, so the stream does not have them
            view = stream if isinstance(stream, str) else "NEW_AND_OLD_IMAGES"
            t.update(StreamSpecification={"StreamEnabled": True, "StreamViewType": view})
    return t


def stream(name: str, shards: int, region: str | None) -> str:
    import boto3

    with setup():
        boto3.client("kinesis", region_name=region).create_stream(StreamName=name, ShardCount=shards)
    return name


def queue(
    name: str,
    region: str | None,
    visibility_timeout: int | None = None,
    delay_seconds: int | None = None,
    dead_letter: str | None = None,
    max_receive_count: int | None = None,
    content_based_deduplication: bool = False,
) -> str:
    import boto3

    fifo = name.endswith(".fifo")
    check_seconds("visibility_timeout", visibility_timeout, MAX_VISIBILITY)
    check_seconds("delay_seconds", delay_seconds, MAX_DELAY)
    if (dead_letter is None) != (max_receive_count is None):
        raise ValueError(f"queue {name!r}: dead_letter and max_receive_count go together (they are its redrive policy)")
    if dead_letter is not None and dead_letter.endswith(".fifo") != fifo:  # API_CreateQueue, the note on RedrivePolicy
        raise ValueError(f"queue {name!r}: a FIFO queue has a FIFO dead-letter queue, a standard queue a standard one")
    if content_based_deduplication and not fifo:
        raise ValueError(f"queue {name!r}: content_based_deduplication is for a FIFO queue, whose name ends in .fifo")
    attributes = {
        "FifoQueue": "true" if fifo else None,
        "ContentBasedDeduplication": "true" if content_based_deduplication else None,
        "VisibilityTimeout": None if visibility_timeout is None else str(visibility_timeout),
        "DelaySeconds": None if delay_seconds is None else str(delay_seconds),
    }
    given = {k: v for k, v in attributes.items() if v is not None}
    sqs = boto3.client("sqs", region_name=region)
    with setup():
        url: str = sqs.create_queue(QueueName=name, **({"Attributes": given} if given else {}))["QueueUrl"]
    if visibility_timeout is not None and not _simulated("sqs"):
        from moto.sqs.models import sqs_backends

        # moto's queue has 30 seconds also when nobody said so: the poller needs to know (moto_queue.py)
        account = url.rstrip("/").split("/")[-2]
        made: Any = sqs_backends[account][sqs.meta.region_name].queues[name]
        made.mockkit_visibility = visibility_timeout
    if dead_letter is not None and max_receive_count is not None:
        if not _has_queue(sqs, dead_letter):
            queue(dead_letter, region)
        redrive(name, dead_letter, max_receive_count, region)
    return url


def _has_queue(sqs: Any, name: str) -> bool:
    try:
        with setup():
            sqs.get_queue_url(QueueName=name)
    except sqs.exceptions.QueueDoesNotExist:
        return False
    return True


def queue_arn(name: str, region: str | None) -> str:
    import boto3

    sqs = boto3.client("sqs", region_name=region)
    if not _has_queue(sqs, name):
        raise MockError(f"no queue {name!r} in {sqs.meta.region_name}: make it first, with mockkit.queue({name!r})")
    with setup():
        url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
        arn: str = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    return arn


def redrive(name: str, dead_letter: str, max_receive_count: int, region: str | None) -> None:
    """The queue's redrive policy."""
    import boto3

    if max_receive_count < 1:
        raise ValueError(f"queue {name!r}: max_receive_count must be at least 1, not {max_receive_count}")
    sqs = boto3.client("sqs", region_name=region)
    policy = {"deadLetterTargetArn": queue_arn(dead_letter, region), "maxReceiveCount": max_receive_count}
    with setup():
        url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
        sqs.set_queue_attributes(QueueUrl=url, Attributes={"RedrivePolicy": json.dumps(policy)})


def _account() -> str:
    """The account moto works in now (see access.at)."""
    return os.environ.get("MOTO_ACCOUNT_ID", ACCOUNT)


def _target_arn(to: str, region: str, kinds: tuple[str, ...]) -> tuple[str, str]:
    """Where a subscription, rule or notification sends, written as a source of `story.on`: "pack" or "sqs:pack",
    "lambda:mailer", "sns:orders", or an ARN. Returns the service and the ARN. A function need not exist."""
    if to.startswith("arn:") and to.split(":")[2] in kinds:
        return to.split(":")[2], to
    kind, _, name = to.rpartition(":")
    kind = kind or "sqs"
    if kind not in kinds or not name:
        raise MockError(f"{to!r}: use a queue name, or one of {', '.join(f'{k}:name' for k in kinds)}")
    if kind == "sqs":
        return kind, queue_arn(name, region)
    return kind, f"arn:aws:{kind}:{region}:{_account()}:{'function:' if kind == 'lambda' else ''}{name}"


def subscription(
    topic: str, to: str, filter_policy: dict | None, filter_scope: str, raw: bool, region: str | None
) -> str:
    import boto3

    scopes = {"attributes": "MessageAttributes", "body": "MessageBody"}
    if filter_scope not in scopes:
        raise ValueError(f"filter_scope is one of {', '.join(scopes)}, not {filter_scope!r}")
    sns = boto3.client("sns", region_name=region)
    place = sns.meta.region_name
    kind, arn = _target_arn(to, place, ("sqs", "lambda"))
    # https://docs.aws.amazon.com/sns/latest/dg/sns-large-payload-raw-message-delivery.html names no function
    if raw and kind == "lambda":
        raise ValueError(f"subscription of {to!r}: raw delivery is for a queue; a function always gets the SNS event")
    attributes = {} if filter_policy is None else {"FilterPolicyScope": scopes[filter_scope]}
    attributes |= {} if filter_policy is None else {"FilterPolicy": json.dumps(filter_policy)}
    attributes |= {"RawMessageDelivery": "true"} if raw else {}
    topic_arn = topic if topic.startswith("arn:") else f"arn:aws:sns:{place}:{_account()}:{topic}"
    with setup():
        try:
            made: str = sns.subscribe(TopicArn=topic_arn, Protocol=kind, Endpoint=arn, Attributes=attributes)[
                "SubscriptionArn"
            ]
        except sns.exceptions.NotFoundException:
            raise MockError(f"no topic {topic!r} in {place}: make it first, with mockkit.topic({topic!r})") from None
    return made


def rule(name: str, pattern: dict, to: Iterable[str], bus: str, enabled: bool, region: str | None) -> str:
    import boto3

    if not pattern:
        raise ValueError(f"rule {name!r}: the pattern is empty, so it matches nothing; say e.g. {{'source': ['shop']}}")
    events = boto3.client("events", region_name=region)
    arns = [_target_arn(t, events.meta.region_name, ("sqs", "lambda"))[1] for t in to]
    if not arns:
        raise ValueError(f"rule {name!r}: to= names no target, e.g. to=['pack', 'lambda:audit']")
    fifo = [a for a in arns if a.endswith(".fifo")]
    if fifo:
        raise ValueError(f"rule {name!r}: a FIFO queue as target needs a MessageGroupId; make this rule with boto3")
    with setup():
        if bus not in [b["Name"] for b in events.list_event_buses()["EventBuses"]]:
            events.create_event_bus(Name=bus)
        state = "ENABLED" if enabled else "DISABLED"
        events.put_rule(Name=name, EventBusName=bus, EventPattern=json.dumps(pattern), State=state)
        targets = [{"Id": str(i + 1), "Arn": a} for i, a in enumerate(arns)]
        events.put_targets(Rule=name, EventBusName=bus, Targets=targets)
    return name


CONFIGURATIONS = {
    "sqs": ("QueueConfigurations", "QueueArn"),
    "sns": ("TopicConfigurations", "TopicArn"),
    "lambda": ("LambdaFunctionConfigurations", "LambdaFunctionArn"),
}


def notification(bucket: str, to: str, events: Iterable[str], prefix: str, suffix: str, region: str | None) -> None:
    """Adds one notification; those the bucket has stay."""
    import boto3
    from moto.s3 import notifications

    s3 = boto3.client("s3", region_name=region)
    kind, arn = _target_arn(to, s3.meta.region_name, tuple(CONFIGURATIONS))
    if arn.endswith(".fifo"):
        # https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-event-types-and-destinations.html
        raise ValueError(f"notification to {to!r}: S3 does not send to a FIFO queue or topic")
    part, arn_name = CONFIGURATIONS[kind]
    one: dict[str, Any] = {arn_name: arn, "Events": [e if e.startswith("s3:") else f"s3:{e}" for e in events]}
    rules = [{"Name": n, "Value": v} for n, v in (("prefix", prefix), ("suffix", suffix)) if v]
    if rules:
        one["Filter"] = {"Key": {"FilterRules": rules}}
    # S3 sends an s3:TestEvent when a notification is set up; this one was there before the test
    with setup(), mock.patch.object(notifications, "send_test_event", lambda **_: None):
        config = s3.get_bucket_notification_configuration(Bucket=bucket)
        config.pop("ResponseMetadata", None)
        config.setdefault(part, []).append(one)
        s3.put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration=config)


def bucket(name: str, region: str | None) -> str:
    import boto3

    s3 = boto3.client("s3", region_name=region)
    place = s3.meta.region_name
    extra = {} if place == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": place}}
    with setup():
        s3.create_bucket(Bucket=name, **extra)
    return name


def topic(name: str, region: str | None) -> str:
    import boto3

    extra = {"Attributes": {"FifoTopic": "true"}} if name.endswith(".fifo") else {}
    with setup():
        arn: str = boto3.client("sns", region_name=region).create_topic(Name=name, **extra)["TopicArn"]
    return arn
