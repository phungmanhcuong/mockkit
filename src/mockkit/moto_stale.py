"""A look at a table in moto as it was before the last write, for the weather's stale reads. moto answers the read
from a copy of the table that holds the old items, under a name of its own, so another thread may write meanwhile."""

from __future__ import annotations

import base64
import copy
import functools
import itertools
import os
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

Old = list[tuple[Any, Any, Any]]  # hash key, range key, the item (None: there was none)
_NUMBER = itertools.count(1)


def _tables(region: str) -> dict[str, Any]:
    from moto.core.models import DEFAULT_ACCOUNT_ID
    from moto.dynamodb.models import dynamodb_backends

    tables: dict[str, Any] = dynamodb_backends[os.environ.get("MOTO_ACCOUNT_ID", DEFAULT_ACCOUNT_ID)][region].tables
    return tables


def items(region: str, table: str, attributes: list[dict]) -> Old:
    """The items with these attributes' keys, as they are now."""
    from moto.dynamodb.models.dynamo_type import DynamoType

    held = _tables(region).get(table)
    out: Old = []
    if held is None:
        return out
    for a in attributes:
        names = [n for n in (held.hash_key_attr, held.range_key_attr) if n is not None]
        if not all(n in a for n in names):  # moto refuses the write
            continue
        key = [DynamoType(_as_moto(a[n])) for n in names]
        out.append((key[0], key[1] if len(key) > 1 else None, copy.deepcopy(held.get_item(*key))))
    return out


def _as_moto(value: dict) -> dict:
    """moto sees a binary value as the base64 text of the request."""
    return {k: base64.b64encode(v).decode() if isinstance(v, bytes) else v for k, v in value.items()}


def some_key(region: str, table: str, index: str | None) -> dict | None:
    """The key of an item of the table, as a LastEvaluatedKey; None when there is no item to name."""
    held = _tables(region).get(table)
    if held is None:
        return None
    names = {n for n in (held.hash_key_attr, held.range_key_attr) if n is not None}
    names |= {k["AttributeName"] for i in held.all_indexes() if i.name == index for k in i.schema}
    for item in held.all_items():
        attributes = item.to_json()["Attributes"]
        if names <= set(attributes):
            return {n: {k: base64.b64decode(v) if k == "B" else v for k, v in attributes[n].items()} for n in names}
    return None


def read(operation: str, sent: dict, region: str, table: str, old: Old) -> dict | None:
    """What this read answers from the old items; None when that is what it answers now."""
    from .moto_backend import setup

    tables = _tables(region)
    if table not in tables:
        return None
    client = _reader(region)
    past, name = _with(tables[table], old), f"mockkit-past-{next(_NUMBER)}"
    tables[name] = past
    try:
        with setup():
            now = client._make_api_call(operation, sent)
            then = client._make_api_call(operation, _renamed(sent, table, name))
    except (ClientError, BotoCoreError):  # the call itself will say so
        return None
    finally:
        del tables[name]
    del now["ResponseMetadata"], then["ResponseMetadata"]
    then = _back(then, table, name)
    return None if then == now else then


@functools.cache
def _reader(region: str) -> Any:
    """A client of our own; kept, because making one takes longer than the reads."""
    import boto3

    keys = {"aws_access_key_id": "mockkit", "aws_secret_access_key": "mockkit"}
    return boto3.client("dynamodb", region_name=region, **keys)


def _with(held: Any, old: Old) -> Any:
    """A copy of the table with these items as they were; a change of it does not reach the table."""
    past = copy.copy(held)
    past.stream_shard = None
    past.items = held.items.copy()
    if held.range_key_attr is not None:
        for key, group in held.items.items():
            past.items[key] = dict(group)
    for hash_key, range_key, item in old:
        group = past.items if range_key is None else past.items[hash_key]
        key = hash_key if range_key is None else range_key
        if item is None:
            group.pop(key, None)
        else:
            group[key] = item
    return past


def _renamed(sent: dict, table: str, name: str) -> dict:
    if "RequestItems" not in sent:
        return {**sent, "TableName": name}
    return {
        **sent,
        "RequestItems": {name if k.rpartition("/")[2] == table else k: v for k, v in sent["RequestItems"].items()},
    }


def _back(answer: Any, table: str, name: str) -> Any:
    """The answer with the table's own name in it."""
    if isinstance(answer, dict):
        return {table if k == name else k: _back(v, table, name) for k, v in answer.items()}
    if isinstance(answer, list):
        return [_back(v, table, name) for v in answer]
    return table if isinstance(answer, str) and answer == name else answer
