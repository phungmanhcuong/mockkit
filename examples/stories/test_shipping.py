"""Shipping: quotes and labels from the carrier."""

import inventory

from mockkit.story import feature

pytestmark = feature("Shipping")


def test_a_busy_carrier_is_asked_again(story):
    """A shipping quote survives a carrier that is briefly busy."""
    story.given("the carrier is busy once, then quotes 15.00", stub="shipping/carrier_busy_once")
    quote = story.when("the customer asks to ship 2 kettles to Singapore", inventory.shipping_quote, "kettle", 2, "SG")
    with story.then("the customer is quoted 15.00"):
        assert quote.value == 1500


def test_a_label_is_created_for_an_order(story):
    """A shipping label is created for an order, following the carrier's contract."""
    story.given("the carrier creates labels", stub="shipping/label_created")
    label = story.when("a label is requested for order o-9 weighing 750 g", inventory.create_label, "o-9", 750)
    with story.then("the label belongs to order o-9 and has a PDF link"):
        assert label.value["order_id"] == "o-9"
        assert label.value["label_url"].endswith(".pdf")
