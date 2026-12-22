"""An HTTP request and a DynamoDB stream, tested as AWS delivers them."""

import json

import order_events
import pytest

from mockkit import sources
from mockkit.sources import Change

pytestmark = pytest.mark.mockkit(moto=["dynamodb"])


def test_an_order_sent_over_http_is_counted_as_a_sale(story, mockkit, tables):
    """A customer orders through the API, and the sales figures follow."""
    story.on("dynamodb:orders", "the sale is counted", order_events.count_sales, report_batch_item_failures=True)
    request = sources.http_api("POST", "/orders", json={"sku": "kettle", "qty": 2}, route="POST /orders")
    created = story.when("Ann orders 2 kettles", mockkit.invoke, order_events.api, request)
    with story.then("the API says the order is created"):
        assert created.value.status == 201
    with story.then("2 kettles are sold"):
        assert tables.get_item(Key={"pk": "kettle"})["Item"]["sold"] == 2


def test_an_unknown_order_is_a_404(mockkit, tables):
    r = mockkit.invoke(order_events.api, sources.http_api("GET", "/orders/o-9", route="GET /orders/{id}"))
    assert (r.status, r.json()) == (404, {"error": "no such order"})


def test_an_order_the_function_cannot_read_does_not_stop_the_later_ones(story, mockkit, tables):
    story.on(
        "dynamodb:orders",
        "the sale is counted",
        order_events.count_sales,
        batch_size=1,
        report_batch_item_failures=True,
        retries=1,
        on_failure="sales-problems",
    )
    broken = sources.http_api("POST", "/orders", json={"qty": 1}, route="POST /orders")
    good = sources.http_api("POST", "/orders", json={"sku": "mug", "qty": 3}, route="POST /orders")
    with story.when("an order without a product arrives, then a good one"):
        mockkit.invoke(order_events.api, broken)
        mockkit.invoke(order_events.api, good)
    with story.then("the good one is counted"):
        assert tables.get_item(Key={"pk": "mug"})["Item"]["sold"] == 3
    with story.then("the team has a note of the other"):
        (note,) = story.dead_letters("sales-problems")
        assert json.loads(note)["DDBStreamBatchInfo"]["batchSize"] == 1


def test_a_changed_order_is_not_a_second_sale(mockkit, tables):
    old, new = {"pk": "o-1", "sku": "mug", "qty": 1}, {"pk": "o-1", "sku": "mug", "qty": 1, "status": "PAID"}
    mockkit.invoke(order_events.count_sales, sources.dynamodb_stream("orders", Change(old, new)))
    assert "Item" not in tables.get_item(Key={"pk": "mug"})
