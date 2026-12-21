"""The code under test: reads an order, asks the shipping API for a label, queues the order."""

import json
import os

import boto3
import requests

QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/ship"


def ship(order_id: str) -> str:
    item = boto3.client("dynamodb").get_item(TableName="orders", Key={"pk": {"S": order_id}}).get("Item")
    if item is None:
        raise KeyError(f"no order {order_id}")
    if item["status"]["S"] != "paid":
        return "skipped"
    reply = requests.post(os.environ["SHIPPING_URL"] + "/v1/labels", json={"order": order_id}, timeout=5)
    label = reply.json()["label"]
    boto3.client("sqs").send_message(QueueUrl=QUEUE, MessageBody=json.dumps({"id": order_id, "label": label}))
    return "queued"
