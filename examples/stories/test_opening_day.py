"""Opening day: what customers may take from a shop that has just opened."""

import inventory
import pytest

from mockkit.story import feature

pytestmark = [feature("Opening day"), pytest.mark.mockkit(moto=["dynamodb"])]
SHELF = [{"product": "kettle", "qty": 12}, {"product": "mug", "qty": 3}]


@pytest.fixture(autouse=True)
def shop(story, mockkit):
    """Told by a fixture, so the document says it once, as the background of all stories here."""
    items = [{"pk": f"SKU#{row['product']}", "qty": row["qty"]} for row in SHELF]
    fill = lambda: mockkit.table("inventory", *items, region=inventory.REGION)  # noqa: E731 - the same rows as shown
    story.given("these products are in stock", table=SHELF, run=fill)


def test_a_customer_takes_some(story):
    """What a customer takes is no longer there."""
    story.when("a customer reserves 2 kettles", inventory.reserve, "kettle", 2)
    with story.then("10 kettles are left"):
        assert inventory.get_stock("kettle") == 10


@feature(rule="Nobody gets more than there is")
class TestLimits:
    def test_the_last_ones(self, story):
        """A customer may take the last ones."""
        story.when("a customer reserves 3 mugs", inventory.reserve, "mug", 3)
        with story.then("no mug is left"):
            assert inventory.get_stock("mug") == 0

    def test_one_too_many(self, story):
        """A customer cannot take one more."""
        asked = story.when("a customer reserves 4 mugs", inventory.reserve, "mug", 4)
        with story.then("the customer is refused"):
            assert asked.raised(inventory.OutOfStock)
        with story.then("3 mugs are still there"):
            assert inventory.get_stock("mug") == 3
