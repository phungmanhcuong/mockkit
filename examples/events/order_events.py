"""The code under test: an HTTP API takes orders, and the orders table's stream keeps the sales per product.

`api`           Lambda behind an API Gateway HTTP API: POST /orders stores an order, GET /orders/{id} reads one.
`count_sales`   Lambda on the stream of the orders table: adds each new order to the sales table.

Nothing here knows about mockkit.
"""

from __future__ import annotations

import json
import os
from typing import Any

import boto3


def _table(name: str) -> Any:
    return boto3.resource("dynamodb").Table(os.environ[name])


def _answer(status: int, body: dict) -> dict:
    # DynamoDB numbers come back as Decimal, which json.dumps refuses
    text = json.dumps(body, default=int)
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": text}


def api(event: dict, context: Any) -> dict:
    if event["routeKey"] == "GET /orders/{id}":
        found = _table("ORDERS_TABLE").get_item(Key={"pk": event["pathParameters"]["id"]}).get("Item")
        return _answer(200, found) if found else _answer(404, {"error": "no such order"})
    order = json.loads(event["body"])
    if order["qty"] < 1:
        return _answer(400, {"error": "qty must be at least 1"})
    item = {"pk": f"o-{context.aws_request_id}", **order}
    _table("ORDERS_TABLE").put_item(Item=item)
    return _answer(201, item)


def count_sales(event: dict, context: Any) -> dict:
    for record in event["Records"]:
        if record["eventName"] != "INSERT":
            continue
        order = record["dynamodb"]["NewImage"]
        try:
            _table("SALES_TABLE").update_item(
                Key={"pk": order["sku"]["S"]},
                UpdateExpression="ADD sold :qty",
                ExpressionAttributeValues={":qty": int(order["qty"]["N"])},
            )
        except KeyError:  # an order this code cannot read: Lambda starts again from here
            return {"batchItemFailures": [{"itemIdentifier": record["dynamodb"]["SequenceNumber"]}]}
    return {"batchItemFailures": []}
