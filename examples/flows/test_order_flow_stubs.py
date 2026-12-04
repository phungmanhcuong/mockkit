"""An order is placed, packed and shipped. mockkit's own stubs remember what each step saved."""

import fulfilment

from mockkit.story import feature

pytestmark = feature("Fulfilment")


def test_an_order_is_packed_and_shipped(story):
    """An order that is placed gets packed and shipped, and the customer gets the tracking number."""
    story.given("2 kettles can be taken from stock", stub="stock/kettles_2_can_be_taken")
    story.given("orders are stored and packing jobs queued", stub="orders/stored_and_queued_for_packing")
    story.given("the carrier sells label L-77 for 1500 g", stub="carrier/label_L77_for_1500_g")
    story.given("the label is saved with the order", stub="orders/label_saved_and_queued_for_shipping")
    story.given("the order can be marked shipped", stub="orders/marked_shipped")
    story.given("Ann can be mailed her tracking number", stub="mail/tracking_mailed_to_ann")
    story.on("pack", "the warehouse packs the order", fulfilment.pack_handler)
    story.on("ship", "the order is shipped", fulfilment.ship_handler)
    order = story.when("Ann orders 2 kettles", fulfilment.place_order, "kettle", 2, "ann@example.com")
    with story.then("Ann gets an order number"):
        assert order.value.startswith("o-")
