"""Stock: how many items the warehouse holds, and what a customer may reserve."""

import inventory
import pytest

from mockkit.story import Fact, feature

pytestmark = feature("Stock")


def test_clerk_sees_the_stock_of_a_product(story):
    """A clerk sees how many kettles are in stock."""
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    stock = story.when("the clerk looks up kettles", inventory.get_stock, "kettle")
    with story.then("the clerk sees 12 kettles"):
        assert stock.value == 12


def test_customer_cannot_reserve_more_than_in_stock(story):
    """A customer cannot reserve more kettles than are in stock."""
    story.given("12 kettles are in stock", stub="stock/kettles_12_cannot_cover_50")
    reservation = story.when("the customer reserves 50 kettles", inventory.reserve, "kettle", 50)
    with story.then("the reservation is refused as out of stock"):
        assert reservation.raised(inventory.OutOfStock)


def test_a_busy_database_does_not_fail_the_lookup(story):
    """A moment when the stock database is busy does not fail a stock lookup."""
    story.given(
        "12 kettles are in stock, and the stock database is busy for one moment", stub="stock/read_throttled_once"
    )
    stock = story.when("the clerk looks up kettles", inventory.get_stock, "kettle")
    with story.then("the clerk still sees 12 kettles"):
        assert stock.value == 12


def in_stock(sku: str, qty: int) -> Fact:
    """The business fact and its stub from the same numbers, so the text cannot drift from the data."""
    return Fact(
        f"{qty} {sku if qty == 1 else sku + 's'} {'is' if qty == 1 else 'are'} in stock",
        {
            "aws": [
                {
                    "service": "dynamodb",
                    "operation": "GetItem",
                    "plain": True,
                    "match": {"Key": {"pk": f"SKU#{sku}"}},
                    "response": {"Item": {"pk": f"SKU#{sku}", "qty": qty}},
                }
            ]
        },
    )


@pytest.mark.parametrize(
    "qty", [pytest.param(0, id="sold out"), pytest.param(1, id="last one"), pytest.param(250, id="pallet")]
)
def test_stock_is_reported_as_stored(story, qty):
    """Stock is reported exactly as the warehouse stores it."""
    story.given(in_stock("kettle", qty))
    stock = story.when("the clerk looks up kettles", inventory.get_stock, "kettle")
    with story.then(f"the clerk sees {qty} {'kettle' if qty == 1 else 'kettles'}"):
        assert stock.value == qty
