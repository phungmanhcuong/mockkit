"""The code under test for the flow examples: an order goes A -> B -> C.

A `place_order`      takes stock and stores the order (DynamoDB), then queues a packing job (SQS).
B `pack_handler`     Lambda on that queue: reads the order, buys a label from the carrier (HTTP), stores the label id,
                     then queues a shipment.
C `ship_handler`     Lambda on the shipment queue: marks the order shipped and tells the customer (HTTP).

The order id is generated in A, the label id comes from the carrier in B. Nothing here knows about mockkit.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = "ap-southeast-1"
# A Lambda function must not hang on a slow call until its own timeout: every client gets explicit limits.
CLIENT = Config(connect_timeout=3, read_timeout=10, retries={"max_attempts": 3})
WEIGHT_G = {"kettle": 750, "mug": 300}
PRICE_CENTS = {"kettle": 3150, "mug": 900}


def _table(name: str) -> Any:
    return boto3.resource("dynamodb", region_name=REGION, config=CLIENT).Table(os.environ[name])


def _send(queue: str, body: dict) -> None:
    sqs = boto3.client("sqs", region_name=REGION, config=CLIENT)
    sqs.send_message(QueueUrl=os.environ[queue], MessageBody=json.dumps(body))


# -- A ----------------------------------------------------------------------------------------------------------
def place_order(sku: str, qty: int, email: str) -> str:
    order_id = f"o-{uuid.uuid4().hex[:8]}"
    _table("INVENTORY_TABLE").update_item(
        Key={"pk": f"SKU#{sku}"},
        UpdateExpression="SET qty = qty - :n",
        ConditionExpression="qty >= :n",
        ExpressionAttributeValues={":n": qty},
    )
    _table("ORDERS_TABLE").put_item(
        Item={
            "pk": f"ORDER#{order_id}",
            "sku": sku,
            "qty": qty,
            "email": email,
            "total_cents": PRICE_CENTS[sku] * qty,
            "status": "PLACED",
        }
    )
    _send("PACK_QUEUE", {"order_id": order_id, "weight_g": WEIGHT_G[sku] * qty})
    return order_id


# -- B ----------------------------------------------------------------------------------------------------------
def pack_handler(event: dict, context: Any = None) -> None:
    for record in event["Records"]:
        job = json.loads(record["body"])
        # the order was written a moment ago: a read without ConsistentRead may not see it yet
        order = _table("ORDERS_TABLE").get_item(Key={"pk": f"ORDER#{job['order_id']}"}, ConsistentRead=True)["Item"]
        label_id = order.get("label_id")  # the same message can arrive twice: buy one label only
        if label_id is None:
            r = requests.post(
                f"{os.environ['CARRIER_URL']}/v1/labels",
                json={
                    "order_id": job["order_id"],
                    "weight_g": job["weight_g"],
                    "insured_cents": int(order["total_cents"]),
                },
                timeout=5,
            )
            r.raise_for_status()
            label_id = r.json()["label_id"]
            _table("ORDERS_TABLE").update_item(
                Key={"pk": f"ORDER#{job['order_id']}"},
                UpdateExpression="SET label_id = :l, #s = :s",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":l": label_id, ":s": "LABELLED"},
            )
        _send("SHIP_QUEUE", {"order_id": job["order_id"], "label_id": label_id})


# -- C ----------------------------------------------------------------------------------------------------------
def ship_handler(event: dict, context: Any = None) -> None:
    for record in event["Records"]:
        shipment = json.loads(record["body"])
        key = {"pk": f"ORDER#{shipment['order_id']}"}
        try:
            order = _table("ORDERS_TABLE").update_item(
                Key=key,
                UpdateExpression="SET #s = :s",
                ConditionExpression="label_id = :l AND #s <> :s",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":s": "SHIPPED", ":l": shipment["label_id"]},
                ReturnValues="ALL_NEW",
            )["Attributes"]
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            order = _table("ORDERS_TABLE").get_item(Key=key, ConsistentRead=True).get("Item", {})
            if order.get("status") != "SHIPPED":
                raise
            continue  # already shipped: the same message arrived twice, the customer has the mail
        requests.post(
            f"{os.environ['MAIL_URL']}/v1/mails",
            json={"to": order["email"], "order_id": shipment["order_id"], "tracking": shipment["label_id"]},
            timeout=5,
        ).raise_for_status()
