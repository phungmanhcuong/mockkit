"""The code under test: pays a refund through a payment API, notes it on the order, tells the warehouse."""

import json
import os

import boto3
import requests


def text(order: dict) -> str:
    """No call to anything: no mock needed."""
    return f"{order['cents'] / 100:.2f} for order {order['pk']}"


def refund(order: dict) -> str:
    answer = requests.post(
        f"{os.environ['PAY_URL']}/v1/refunds",
        json={"order": order["pk"], "cents": order["cents"]},
        timeout=5,
    )
    if answer.status_code == 422:
        return "declined"
    answer.raise_for_status()
    return str(answer.json()["status"])


def note(order: dict, status: str) -> None:
    boto3.resource("dynamodb").Table("orders").update_item(
        Key={"pk": order["pk"]},
        UpdateExpression="SET refund = :r",
        ExpressionAttributeValues={":r": status},
    )


def tell_warehouse(order: dict) -> str:
    sent = boto3.client("sqs").send_message(QueueUrl=os.environ["RETURNS_QUEUE"], MessageBody=json.dumps(order))
    return str(sent["MessageId"])
