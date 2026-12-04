"""moto under mockkit: for the services you name, a call no stub matches is answered by moto, which keeps state.
Stubs still come first (a throttle, an error), and every other service stays strict."""

from __future__ import annotations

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
    return m


def attach(client: Any) -> None:
    """A client created before moto was imported has no moto hook: its call would go to real AWS. Give it the hook."""
    from moto.core.models import botocore_stubber, patch_client

    if not botocore_stubber.enabled:
        raise MockError("moto is not active, so this call would go to real AWS")
    patch_client(client)


def table(name: str, items: tuple[dict, ...], key: str, sort: str | None, region: str | None) -> Any:
    import boto3

    keys = [(key, "HASH")] + ([(sort, "RANGE")] if sort else [])
    t = boto3.resource("dynamodb", region_name=region).create_table(
        TableName=name,
        KeySchema=[{"AttributeName": k, "KeyType": kind} for k, kind in keys],
        AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k, _ in keys],
        BillingMode="PAY_PER_REQUEST",
    )
    for item in items:
        t.put_item(Item=item)
    return t


def queue(name: str, region: str | None) -> str:
    import boto3

    extra = {"Attributes": {"FifoQueue": "true"}} if name.endswith(".fifo") else {}
    url: str = boto3.client("sqs", region_name=region).create_queue(QueueName=name, **extra)["QueueUrl"]
    return url
