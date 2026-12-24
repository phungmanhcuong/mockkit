"""The code under test: what a customer still has to pay, over all pages of the answer."""

import boto3


def open_amount(customer: str) -> dict:
    pages = boto3.client("dynamodb").get_paginator("query")
    found = pages.paginate(
        TableName="invoices",
        KeyConditionExpression="customer = :c",
        ExpressionAttributeValues={":c": {"S": customer}},
    )
    cents = [int(i["cents"]["N"]) for page in found for i in page["Items"] if i["status"]["S"] == "OPEN"]
    return {"invoices": len(cents), "cents": sum(cents)}
