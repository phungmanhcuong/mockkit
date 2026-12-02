"""Pricing: prices with tax, from the tax service."""

import inventory

from mockkit.story import feature

pytestmark = feature("Pricing")


def test_singapore_prices_include_gst(story):
    """Singapore prices include 9% GST."""
    story.given("the tax service charges 9% GST in Singapore", stub="pricing/singapore_gst_9_percent")
    price = story.when("a 10.00 item is priced for Singapore", inventory.price_with_tax, 1000, "SG")
    with story.then("the price is 10.90"):
        assert price.value == 1090


def test_an_unknown_country_cannot_be_priced(story):
    """An item cannot be priced for a country the tax service does not know."""
    story.given("the tax service does not know country XX", stub="pricing/unknown_country_fails")
    price = story.when("a 10.00 item is priced for XX", inventory.price_with_tax, 1000, "XX")
    with story.then("pricing fails and says which country is unknown"):
        assert price.raised(inventory.TaxError)
        assert "unknown country XX" in str(price.error)
