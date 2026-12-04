"""An order is placed, packed and shipped. moto keeps the orders; the carrier and the mail service are stubs."""

import fulfilment
import pytest

from mockkit.story import feature

pytestmark = [feature("Fulfilment"), pytest.mark.mockkit(moto=["dynamodb", "sqs"])]
ANN = "ann@example.com"


@pytest.fixture
def orders(mockkit, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", fulfilment.REGION)
    monkeypatch.setenv("PACK_QUEUE", mockkit.queue("pack"))
    monkeypatch.setenv("SHIP_QUEUE", mockkit.queue("ship"))
    return mockkit.table("orders")


@pytest.mark.parametrize("delivery", ["after", "at_once", "twice"])
def test_an_order_is_packed_and_shipped(story, mockkit, orders, delivery):
    """An order is shipped once and mailed once, however its messages are delivered."""
    story.delivery = delivery
    story.given("12 kettles are in stock", run=lambda: mockkit.table("inventory", {"pk": "SKU#kettle", "qty": 12}))
    story.given("the carrier sells label L-77 for 1500 g", stub="carrier/label_L77")
    story.given("Ann can be mailed her tracking number", stub="mail/mail_to_ann")
    story.on("pack", "the warehouse packs the order", fulfilment.pack_handler)
    story.on("ship", "the order is shipped", fulfilment.ship_handler)
    order = story.when("Ann orders 2 kettles", fulfilment.place_order, "kettle", 2, ANN)
    with story.then("the order is shipped with label L-77"):
        saved = orders.get_item(Key={"pk": f"ORDER#{order.value}"})["Item"]
        assert (saved["status"], saved["label_id"]) == ("SHIPPED", "L-77")
    with story.then("the carrier and the mail both name Ann's order"):
        assert {c["json"]["order_id"] for c in mockkit.http.calls} == {order.value}
