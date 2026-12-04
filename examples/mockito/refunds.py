"""A refund service: the code under test for the Mockito-style examples.

Rules the tests must protect:
1. A cancelled order is never refunded: no payment call.
2. The payment service is called exactly once per refund.
3. The pending refund is saved BEFORE the payment call (a crash leaves a trace).
4. The payment's Idempotency-Key is the saved refund id.
5. created_at is UTC with a Z.
6. Tags hold both "refund" and "customer-initiated" (order does not matter: it is a set).
7. The audit message is sent exactly once, from a background thread.
8. The saved amount is in cents.
"""

from __future__ import annotations

import datetime
import json
import os
import threading
import uuid

import boto3
import requests

_ddb = boto3.client("dynamodb", region_name="ap-southeast-1")  # made at import time, before any test starts
TAGS = {"refund", "customer-initiated"}


def refund(order_id: str, amount_cents: int) -> dict:
    table = os.environ["ORDERS_TABLE"]
    order = _ddb.get_item(TableName=table, Key={"pk": {"S": f"ORDER#{order_id}"}}).get("Item")
    if order is None:
        raise LookupError(order_id)
    if order["status"]["S"] == "cancelled":
        return {"status": "skipped"}
    if amount_cents > int(order["total_cents"]["N"]):
        raise ValueError("more than was paid")
    refund_id = f"r-{uuid.uuid4().hex[:12]}"
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    _ddb.put_item(
        TableName=table,
        Item={
            "pk": {"S": f"REFUND#{refund_id}"},
            "order_id": {"S": order_id},
            "amount_cents": {"N": str(amount_cents)},
            "status": {"S": "pending"},
            "created_at": {"S": now},
            "tags": {"SS": list(TAGS)},
        },
    )
    r = requests.post(
        f"{os.environ['PAY_URL']}/v1/refunds",
        json={"amount": amount_cents, "currency": "SGD", "order": order_id},
        headers={"Idempotency-Key": refund_id},
        timeout=5,
    )
    r.raise_for_status()
    psp_id = r.json()["id"]
    _ddb.update_item(
        TableName=table,
        Key={"pk": {"S": f"REFUND#{refund_id}"}},
        UpdateExpression="SET #s = :s, psp_id = :p",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": {"S": "done"}, ":p": {"S": psp_id}},
    )
    threading.Thread(target=_audit, args=(refund_id, order_id, amount_cents)).start()
    return {"status": "done", "refund_id": refund_id}


def _audit(refund_id: str, order_id: str, amount_cents: int) -> None:
    boto3.client("sqs", region_name="ap-southeast-1").send_message(
        QueueUrl=os.environ["AUDIT_QUEUE"],
        MessageBody=json.dumps({"refund_id": refund_id, "order_id": order_id, "amount_cents": amount_cents}),
    )


def order_summary(order_ids: list[str]) -> dict[str, int]:
    """Total paid per order: one GetItem per order (the 'computed answer' writing case)."""
    out = {}
    for oid in order_ids:
        item = _ddb.get_item(TableName=os.environ["ORDERS_TABLE"], Key={"pk": {"S": f"ORDER#{oid}"}})["Item"]
        out[oid] = int(item["total_cents"]["N"])
    return out
