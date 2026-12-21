"""A small service for the JSON-cases example: ships a paid order and queues it."""

import json
import os

import boto3


def ship(order_id: str, priority: str = "normal") -> dict:
    orders = boto3.client("dynamodb")
    item = orders.get_item(TableName=os.environ.get("ORDERS_TABLE", "orders"), Key={"pk": {"S": order_id}}).get("Item")
    if item is None:
        raise KeyError(f"no order {order_id}")
    if item["status"]["S"] != "paid":
        return {"order": order_id, "result": "skipped"}
    boto3.client("sqs").send_message(
        QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/ship",
        MessageBody=json.dumps({"id": order_id, "priority": priority}),
    )
    return {"order": order_id, "result": "queued", "priority": priority}


def handler(event, context):
    """A Lambda handler: ships the order named in the event."""
    out = ship(event["order"], event.get("priority", "normal"))
    return {"statusCode": 200, "body": json.dumps(out), "function": context.function_name}
