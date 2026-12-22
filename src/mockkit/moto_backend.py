"""moto under mockkit: for the services you name, a call no stub matches is answered by moto, which keeps state.
Stubs still come first (a throttle, an error), and every other service stays strict."""

from __future__ import annotations

import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

from .spec import MockError


def start(services: tuple[str, ...]) -> Any:
    """Start moto's `mock_aws`; returns the object to stop."""
    try:
        from moto import mock_aws
    except ImportError:
        raise MockError(f"moto={list(services)}: moto is not installed; install mockkit[moto]") from None
    m = mock_aws()
    m.start()
    if "sns" in services:  # moto refuses 256 KiB whatever the topic says; mockkit.limits knows the topic's own limit
        import moto.sns.models as sns

        return _Raised(m, sns)
    return m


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


def table(
    name: str, items: tuple[dict, ...], key: str, sort: str | None, region: str | None, stream: bool | str = False
) -> Any:
    import boto3

    from .aws import _decimals

    keys = [(key, "HASH")] + ([(sort, "RANGE")] if sort else [])
    first = items[0] if items else {}
    t = boto3.resource("dynamodb", region_name=region).Table(name)
    with setup():
        t.meta.client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": k, "KeyType": kind} for k, kind in keys],
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": _kind(first.get(k, ""))} for k, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
        for item in items:
            t.put_item(Item=_decimals(item))
        if stream:  # after the first items: they were there before the test, so the stream does not have them
            view = stream if isinstance(stream, str) else "NEW_AND_OLD_IMAGES"
            t.update(StreamSpecification={"StreamEnabled": True, "StreamViewType": view})
    return t


def stream(name: str, shards: int, region: str | None) -> str:
    import boto3

    with setup():
        boto3.client("kinesis", region_name=region).create_stream(StreamName=name, ShardCount=shards)
    return name


def queue(name: str, region: str | None) -> str:
    import boto3

    extra = {"Attributes": {"FifoQueue": "true"}} if name.endswith(".fifo") else {}
    with setup():
        url: str = boto3.client("sqs", region_name=region).create_queue(QueueName=name, **extra)["QueueUrl"]
    return url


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
