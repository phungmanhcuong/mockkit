"""Catalogue: the list of products the shop sells."""

import inventory

from mockkit.story import feature

pytestmark = feature("Catalogue")


def test_the_full_catalogue_is_listed_even_when_it_spans_pages(story):
    """The full catalogue is listed, however many pages the database needs to return it."""
    story.given(
        "the catalogue has a kettle, a toaster and a mug, in two pages", stub="catalogue/three_products_on_two_pages"
    )
    products = story.when("the shop lists all products", inventory.all_skus)
    with story.then("all three products are listed, in order"):
        assert products.value == ["kettle", "toaster", "mug"]
