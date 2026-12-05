"""A small order service: ship a paid order."""

import json
import os

import boto3


def ship(order_id):
    table = boto3.resource("dynamodb").Table(os.environ["ORDERS_TABLE"])
    order = table.get_item(Key={"pk": order_id})["Item"]
    if order["status"] != "paid":
        return "skipped"
    label = boto3.client("s3").get_object(Bucket=os.environ["LABELS_BUCKET"], Key=f"{order_id}.txt")["Body"].read()
    message = {"id": order_id, "label": label.decode()}
    boto3.client("sqs").send_message(QueueUrl=os.environ["SHIP_QUEUE"], MessageBody=json.dumps(message))
    table.update_item(
        Key={"pk": order_id},
        UpdateExpression="SET #s = :s",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "shipping"},
    )
    return "queued"
