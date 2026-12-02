"""The code under test for the how-to examples: a small inventory service.

It talks to DynamoDB, a Lambda, Textract, a third-party HTTP API and OpenSearch, the way real code does:
clients are created inside the functions, and endpoints/names come from environment variables.
Nothing here knows about mockkit.
"""

from __future__ import annotations

import json
import os
from typing import Any

import boto3
import requests
from botocore.exceptions import ClientError
from opensearchpy import OpenSearch

REGION = "ap-southeast-1"


class OutOfStock(Exception):
    pass


class TaxError(Exception):
    pass


def _table() -> Any:
    return boto3.resource("dynamodb", region_name=REGION).Table(os.environ["INVENTORY_TABLE"])


# -- DynamoDB ---------------------------------------------------------------------------------------------------
def get_stock(sku: str) -> int | None:
    item = _table().get_item(Key={"pk": f"SKU#{sku}"}).get("Item")
    return int(item["qty"]) if item else None


def reserve(sku: str, n: int) -> None:
    """Take n items, but never go below zero (the condition is the business rule)."""
    try:
        _table().update_item(
            Key={"pk": f"SKU#{sku}"},
            UpdateExpression="SET qty = qty - :n",
            ConditionExpression="qty >= :n",
            ExpressionAttributeValues={":n": n},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise OutOfStock(sku) from e
        raise


def all_skus() -> list[str]:
    """Every SKU, following DynamoDB's pages."""
    skus: list[str] = []
    kwargs: dict = {"ProjectionExpression": "pk"}
    while True:
        page = _table().scan(**kwargs)
        skus += [i["pk"].removeprefix("SKU#") for i in page["Items"]]
        if "LastEvaluatedKey" not in page:
            return skus
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


# -- Lambda -----------------------------------------------------------------------------------------------------
def price_with_tax(amount_cents: int, country: str) -> int:
    r = boto3.client("lambda", region_name=REGION).invoke(
        FunctionName=os.environ["TAX_FUNCTION"],
        Payload=json.dumps({"amount_cents": amount_cents, "country": country}).encode(),
    )
    body = json.loads(r["Payload"].read())
    if "FunctionError" in r:
        raise TaxError(body.get("errorMessage", "unknown"))
    return int(body["total_cents"])


# -- Textract ---------------------------------------------------------------------------------------------------
def invoice_total(document: bytes) -> str:
    """The text on the line after the line that says "Total"."""
    r = boto3.client("textract", region_name=REGION).analyze_document(
        Document={"Bytes": document}, FeatureTypes=["TABLES"]
    )
    lines = [b["Text"] for b in r["Blocks"] if b["BlockType"] == "LINE"]
    return lines[lines.index("Total") + 1]


# -- third-party HTTP API ---------------------------------------------------------------------------------------
def shipping_quote(sku: str, qty: int, country: str) -> int:
    """Ask the carrier for a price; retry once when the carrier is briefly unavailable."""
    for attempt in range(2):
        r = requests.post(
            f"{os.environ['SHIPPING_URL']}/v1/quotes",
            json={"sku": sku, "qty": qty, "country": country},
            headers={"X-Api-Key": os.environ["SHIPPING_KEY"]},
            timeout=5,
        )
        if r.status_code == 503 and attempt == 0:
            continue
        r.raise_for_status()
        return int(r.json()["price_cents"])
    raise RuntimeError("unreachable")


# -- OpenSearch (data plane) ------------------------------------------------------------------------------------
def search_products(text: str) -> list[str]:
    client = OpenSearch(hosts=[os.environ["SEARCH_URL"]], use_ssl=False)
    r = client.search(index="products", body={"query": {"match": {"name": text}}, "size": 5})
    return [h["_source"]["name"] for h in r["hits"]["hits"]]


# -- more cases used by test_cookbook.py ------------------------------------------------------------------------
def restock(sku: str, qty: int, version: int) -> dict:
    """Optimistic locking: write only if nobody changed the item; on conflict return what is stored now."""
    t = _table()
    try:
        t.put_item(
            Item={"pk": f"SKU#{sku}", "qty": qty, "version": version + 1},
            ConditionExpression="version = :v",
            ExpressionAttributeValues={":v": version},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
        return {"saved": True}
    except t.meta.client.exceptions.ConditionalCheckFailedException as e:
        current = e.response.get("Item", {})
        return {"saved": False, "current_version": int(current["version"]["N"])}


def notify_low_stock(sku: str) -> int:
    """Fire-and-forget Lambda call (InvocationType=Event)."""
    r = boto3.client("lambda", region_name=REGION).invoke(
        FunctionName=os.environ["NOTIFY_FUNCTION"], InvocationType="Event", Payload=json.dumps({"sku": sku}).encode()
    )
    return int(r["StatusCode"])


def scan_document_async(bucket: str, key: str) -> list[str]:
    """Multi-page documents: start a Textract job, then read every result page (NextToken)."""
    tx = boto3.client("textract", region_name=REGION)
    job = tx.start_document_analysis(
        DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}}, FeatureTypes=["TABLES"]
    )["JobId"]
    lines, kwargs = [], {"JobId": job}
    while True:
        page = tx.get_document_analysis(**kwargs)
        if page["JobStatus"] != "SUCCEEDED":
            raise RuntimeError(page["JobStatus"])
        lines += [b["Text"] for b in page["Blocks"] if b["BlockType"] == "LINE"]
        if "NextToken" not in page:
            return lines
        kwargs["NextToken"] = page["NextToken"]


def track_parcel(tracking_id: str) -> str | None:
    """Carrier tracking: 404 means unknown; slow answers time out."""
    r = requests.get(f"{os.environ['SHIPPING_URL']}/v1/parcels/{tracking_id}", timeout=0.5)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return str(r.json()["status"])


def index_products(products: list[dict]) -> int:
    """Bulk-index into OpenSearch with gzip-compressed requests; returns how many were indexed."""
    from opensearchpy import helpers

    client = OpenSearch(hosts=[os.environ["SEARCH_URL"]], use_ssl=False, http_compress=True)
    ok, _ = helpers.bulk(client, ({"_index": "products", "_id": p["sku"], "_source": p} for p in products))
    return int(ok)


def search_products_signed(text: str) -> list[str]:
    """OpenSearch Serverless: requests are signed with SigV4 for the `aoss` service."""
    from botocore.credentials import Credentials
    from opensearchpy import AWSV4SignerAuth, RequestsHttpConnection

    host, port = os.environ["SEARCH_URL"].split("//")[1].split(":")
    auth = AWSV4SignerAuth(Credentials("AKIDEXAMPLE", "secret"), REGION, "aoss")
    client = OpenSearch(
        hosts=[{"host": host, "port": int(port)}],
        http_auth=auth,
        use_ssl=False,
        connection_class=RequestsHttpConnection,
    )
    r = client.search(index="products", body={"query": {"match": {"name": text}}})
    return [h["_source"]["name"] for h in r["hits"]["hits"]]


# -- cases for the features learned from similar projects (LOG-229) ---------------------------------------------
async def get_stock_async(sku: str) -> int | None:
    """The same read with an async client (aiobotocore; aioboto3 builds on it)."""
    from aiobotocore.session import get_session

    async with get_session().create_client("dynamodb", region_name=REGION) as ddb:
        r = await ddb.get_item(TableName=os.environ["INVENTORY_TABLE"], Key={"pk": {"S": f"SKU#{sku}"}})
    item = r.get("Item")
    return int(item["qty"]["N"]) if item else None


def parcel_status_or_unknown(tracking_id: str) -> str:
    """Tracking page: a broken connection to the carrier shows "unknown" instead of an error page."""
    try:
        return track_parcel(tracking_id) or "not found"
    except requests.exceptions.ConnectionError:
        return "unknown"


def create_label(order_id: str, weight_g: int) -> dict:
    """Carrier API: POST /v1/labels with the order id and weight; returns the carrier's label record."""
    r = requests.post(
        f"{os.environ['SHIPPING_URL']}/v1/labels",
        json={"order_id": order_id, "weight_g": weight_g},
        headers={"X-Api-Key": os.environ["SHIPPING_KEY"]},
        timeout=5,
    )
    r.raise_for_status()
    return dict(r.json())
