"""Invoicing: reading supplier invoices."""

import inventory

from mockkit.story import feature

pytestmark = feature("Invoicing")


def test_the_total_is_read_from_a_supplier_invoice(story):
    """The total is read from a scanned supplier invoice."""
    story.given("the Meridian Cloud invoice is scanned", stub="invoicing/meridian_invoice")
    total = story.when("the invoice total is extracted", inventory.invoice_total, b"(scanned invoice)")
    with story.then("the total is $31,544.60"):
        assert total.value == "$31,544.60"
