"""A small service that touches every kind of dependency mockkit covers. Clients are created inside the
functions (as real code often does), and endpoints come from environment variables."""
from __future__ import annotations

import json
import os
from decimal import Decimal
from typing import Any

import boto3
import requests
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from opensearchpy import OpenSearch


class Conflict(Exception):
    pass


def table() -> Any:
    return boto3.resource("dynamodb", region_name="ap-southeast-1").Table(os.environ["ORDERS_TABLE"])


def create_order(order_id: str, customer: str, total: Decimal) -> dict:
    item = {"pk": f"ORDER#{order_id}", "sk": "META", "customer": customer, "total": total, "status": "NEW"}
    try:
        table().put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise Conflict(order_id) from e
        raise
    return item


def get_order(order_id: str) -> dict | None:
    return table().get_item(Key={"pk": f"ORDER#{order_id}", "sk": "META"}).get("Item")


def orders_of(customer: str) -> list[dict]:
    """All pages of a GSI query."""
    items: list[dict] = []
    kwargs: dict = {"IndexName": "by_customer", "KeyConditionExpression": Key("customer").eq(customer)}
    while True:
        page = table().query(**kwargs)
        items += page["Items"]
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def price(order: dict) -> dict:
    """Ask the pricing Lambda; a function error becomes an exception."""
    lam = boto3.client("lambda", region_name="ap-southeast-1")
    r = lam.invoke(FunctionName=os.environ["PRICING_FUNCTION"], Payload=json.dumps(order, default=str).encode())
    body = json.loads(r["Payload"].read())
    if "FunctionError" in r:
        raise RuntimeError(f"pricing failed: {body.get('errorMessage')}")
    return dict(body)


def charge(order_id: str, amount_cents: int) -> str:
    """Third-party payment API."""
    r = requests.post(f"{os.environ['PAYMENTS_URL']}/v1/charges", timeout=5,
                      json={"order_id": order_id, "amount": amount_cents, "currency": "usd"},
                      headers={"Idempotency-Key": order_id})
    if r.status_code == 402:
        raise RuntimeError("card declined")
    r.raise_for_status()
    return str(r.json()["id"])


def search_orders(text: str) -> tuple[int, list[str]]:
    """OpenSearch data plane: total hits and order ids."""
    client = OpenSearch(hosts=[os.environ["SEARCH_URL"]], use_ssl=False, verify_certs=False)
    r = client.search(index="orders", body={"query": {"match": {"customer": text}}, "size": 10})
    return r["hits"]["total"]["value"], [h["_id"] for h in r["hits"]["hits"]]


def invoice_tables(document: bytes) -> list[list[list[str]]]:
    """Textract: every table of a one-page invoice as rows of cell texts."""
    tx = boto3.client("textract", region_name="ap-southeast-1")
    r = tx.analyze_document(Document={"Bytes": document}, FeatureTypes=["TABLES"])
    blocks = {b["Id"]: b for b in r["Blocks"]}

    def text(cell: dict) -> str:
        ids = [i for rel in cell.get("Relationships", []) if rel["Type"] == "CHILD" for i in rel["Ids"]]
        return " ".join(blocks[i]["Text"] for i in ids if blocks[i]["BlockType"] == "WORD")

    tables = []
    for t in (b for b in r["Blocks"] if b["BlockType"] == "TABLE"):
        cells = [blocks[i] for rel in t["Relationships"] if rel["Type"] == "CHILD" for i in rel["Ids"]]
        rows: dict[int, list[str]] = {}
        cells = sorted((c for c in cells if c["BlockType"] == "CELL"), key=lambda c: (c["RowIndex"], c["ColumnIndex"]))
        for c in cells:
            rows.setdefault(c["RowIndex"], []).append(text(c))
        tables.append([rows[k] for k in sorted(rows)])
    return tables
