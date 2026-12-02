"""Fidelity check: run the example app against REAL engines, record every AWS call with mockkit, replay the
recording offline through the same app function (results must be equal), and compare the shape of real
responses with the hand-written stubs in examples/mocks.

  uv run python fidelity/record.py local   # DynamoDB Local :8000, Lambda RIE :9001, OpenSearch :9200
  uv run python fidelity/record.py aws     # real AWS (needs credentials, ORDERS_TABLE + PRICING_FUNCTION exist)
"""

from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "examples"))
from app import orders  # noqa: E402

from mockkit import Kit  # noqa: E402

TARGET = sys.argv[1]
OUT = ROOT / "fidelity" / "recorded" / TARGET
OUT.mkdir(parents=True, exist_ok=True)
MOCKS = ROOT / "examples" / "mocks"


def paths(v, p=""):
    """Key paths of a JSON value; list items collapse to [] so lengths do not matter."""
    if isinstance(v, dict):
        out = {p} if p else set()
        for k, x in v.items():
            out |= paths(x, f"{p}.{k}" if p else k)
        return out
    if isinstance(v, list):
        return set().union(*(paths(x, p + "[]") for x in v)) if v else {p + "[]"}
    return {p}


def body(e):
    """Response (or error) of a stub in wire form; plain DynamoDB items are typed first, as mockkit does."""
    from mockkit.aws import service_model, to_json, to_wire

    model = service_model(e["service"]).operation_model(e["operation"])
    if "response" in e:
        r = e["response"]
        return to_json(model.output_shape, to_wire(model.output_shape, r, plain=True)) if e.get("plain") else r
    return {"Error": e["error"].get("code"), **e["error"].get("extra", {})}


rows = []


def scenario(name, fn, stub=None, ignore=()):
    """Live run with recording, then offline replay of the recording; compare result and stub shape."""
    f = OUT / f"{name}.json"
    f.write_text("{}")
    with Kit(f, record=True):
        try:
            live = ("ok", fn())
        except Exception as e:  # noqa: BLE001 - the exception type is part of the result
            live = ("raised", type(e).__name__)
    with Kit(f):
        try:
            replay = ("ok", fn())
        except Exception as e:  # noqa: BLE001
            replay = ("raised", type(e).__name__)
    rec = json.loads(f.read_text())["aws"]
    diff = ""
    if stub:
        s = json.loads((MOCKS / stub).read_text())["aws"]
        real_p = set().union(*(paths(body(e)) for e in rec))
        stub_p = set().union(*(paths(body(e)) for e in s))
        only_stub = sorted(p for p in stub_p - real_p if not any(p.startswith(i) for i in ignore))
        only_real = sorted(p for p in real_p - stub_p if not any(p.startswith(i) for i in ignore))
        diff = f"stub-only={only_stub} real-only={only_real}"
    rows.append((TARGET, name, len(rec), live[0], "equal" if live == replay else f"DIFF {live} vs {replay}", diff))


def setup_table():
    ddb = boto3.client("dynamodb", region_name="ap-southeast-1")
    name = os.environ["ORDERS_TABLE"]
    if TARGET == "local":
        try:
            ddb.delete_table(TableName=name)
            ddb.get_waiter("table_not_exists").wait(TableName=name)
        except ddb.exceptions.ResourceNotFoundException:
            pass
        ddb.create_table(
            TableName=name,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("pk", "sk", "customer")],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "by_customer",
                    "Projection": {"ProjectionType": "ALL"},
                    "KeySchema": [{"AttributeName": "customer", "KeyType": "HASH"}],
                }
            ],
        )
        ddb.get_waiter("table_exists").wait(TableName=name)
    t = orders.table()
    for i in (1, 2):
        t.put_item(
            Item={"pk": f"ORDER#o-{i}", "sk": "META", "customer": "acme", "total": Decimal("12.5"), "status": "NEW"}
        )


def query_pages():
    """Like orders_of(), with Limit=1 so the real engine returns LastEvaluatedKey."""
    t, items, kw = (
        orders.table(),
        [],
        {
            "IndexName": "by_customer",
            "Limit": 1,
            "KeyConditionExpression": boto3.dynamodb.conditions.Key("customer").eq("acme"),
        },
    )
    while True:
        page = t.query(**kw)
        items += [i["pk"] for i in page["Items"]]
        if "LastEvaluatedKey" not in page:
            return sorted(items)
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def conflict_all_old():
    c = boto3.client("dynamodb", region_name="ap-southeast-1")
    try:
        c.put_item(
            TableName=os.environ["ORDERS_TABLE"],
            Item={"pk": {"S": "ORDER#o-1"}, "sk": {"S": "META"}},
            ConditionExpression="attribute_not_exists(pk)",
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except c.exceptions.ConditionalCheckFailedException as e:
        return sorted(e.response.get("Item", {}))
    return None


def main():
    setup_table()
    scenario("order_found", lambda: orders.get_order("o-1"), "order_found.json")
    scenario("order_missing", lambda: orders.get_order("nope"), "order_missing.json")
    scenario("order_conflict", lambda: orders.create_order("o-1", "acme", Decimal("1")), "order_conflict.json")
    scenario("conflict_all_old", conflict_all_old)
    scenario("orders_two_pages", query_pages, "orders_two_pages.json")
    scenario("pricing_ok", lambda: orders.price({"id": "o-1"}), "pricing_ok.json", ignore=("ExecutedVersion",))
    scenario("pricing_error", lambda: orders.price({"id": "o-1", "fail": True}), "pricing_error.json")
    if TARGET == "aws":
        doc = (ROOT / "examples" / "docs" / "invoice.pdf").read_bytes()
        scenario("invoice_textract", lambda: len(orders.invoice_tables(doc)))
    if os.environ.get("SEARCH_URL"):
        import requests

        requests.put(f"{os.environ['SEARCH_URL']}/orders/_doc/o-1?refresh=true", json={"customer": "acme"}, timeout=10)
        requests.put(f"{os.environ['SEARCH_URL']}/orders/_doc/o-2?refresh=true", json={"customer": "acme"}, timeout=10)
        real = requests.post(
            f"{os.environ['SEARCH_URL']}/orders/_search",
            timeout=10,
            json={"query": {"match": {"customer": "acme"}}, "size": 10},
        ).json()
        (OUT / "search_real.json").write_text(json.dumps(real, indent=2, sort_keys=True) + "\n")
        stub = json.loads((MOCKS / "search_acme.json").read_text())["http"][0]["json"]
        live = orders.search_orders("acme")
        with Kit(MOCKS / "search_acme.json") as kit:
            os.environ["SEARCH_URL"], keep = kit.url, os.environ["SEARCH_URL"]
            replay = orders.search_orders("acme")
            os.environ["SEARCH_URL"] = keep
        rows.append(
            (
                TARGET,
                "search_orders",
                0,
                "ok",
                "equal"
                if sorted(live[1]) == sorted(replay[1]) and live[0] == replay[0]
                else f"DIFF {live} vs {replay}",
                f"stub-only={sorted(paths(stub) - paths(real))} real-only={sorted(paths(real) - paths(stub))}",
            )
        )
    with open(ROOT / "fidelity" / f"report_{TARGET}.tsv", "w") as fh:
        fh.write("target\tscenario\trecorded_calls\tlive\treplay_vs_live\tshape_vs_handwritten_stub\n")
        for r in rows:
            fh.write("\t".join(map(str, r)) + "\n")
    for r in rows:
        print(*r, sep=" | ")


if __name__ == "__main__":
    main()
