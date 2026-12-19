"""Product search: how shoppers and the catalogue team use OpenSearch."""

import pytest
import shop_search

from mockkit.story import feature

pytestmark = feature("Product search")


@pytest.fixture(autouse=True)
def search_env(monkeypatch, mockkit):
    monkeypatch.setenv("SEARCH_URL", mockkit.url)
    if mockkit.tls:  # certificate checking stays on: the client trusts mockkit's CA
        monkeypatch.setenv("SEARCH_CA", mockkit.ca_cert)


def test_shopper_finds_products_by_name(story):
    """A shopper who searches for "kettle" sees the matching products, best match first."""
    story.given("two products match 'kettle'", stub="search/two_kettles_match")
    names = story.when("the shopper searches for 'kettle'", shop_search.find, "kettle")
    with story.then("both products are listed, best match first"):
        assert names.value == ["Kettle 1.7 L", "Travel kettle"]


def test_a_busy_cluster_does_not_fail_the_search(story):
    """One rejected request (the cluster is overloaded) is retried and the shopper still gets results."""
    story.given("the cluster rejects one request as overloaded, then answers", stub="search/cluster_busy_once")
    names = story.when("the shopper searches for 'kettle'", shop_search.find, "kettle")
    with story.then("the shopper still sees the kettle"):
        assert names.value == ["Kettle 1.7 L"]


def test_new_products_are_indexed_in_one_request(story):
    """The catalogue team indexes a kettle and a mug together; the index gets exactly those two documents."""
    story.given("the index accepts a bulk request of a kettle and a mug", stub="search/index_accepts_bulk")
    indexed = story.when(
        "the team indexes a kettle and a mug", shop_search.index_products, {"kettle": "Kettle", "mug": "Mug"}
    )
    with story.then("two products are indexed"):
        assert indexed.value == 2


def test_the_team_asks_which_products_are_low_on_stock_in_sql(story):
    """The team asks for products with fewer than 5 in stock, in SQL, and gets their names."""
    story.given("a kettle and a mug have fewer than 5 in stock", stub="search/two_products_low_on_stock")
    names = story.when("the team asks for products below 5 in stock", shop_search.low_stock_names, 5)
    with story.then("the kettle and the mug are listed"):
        assert names.value == ["Kettle", "Mug"]


@pytest.mark.mockkit(tls=True)
def test_search_over_https_checks_the_certificate(story):
    """The search endpoint is HTTPS and the client checks its certificate."""
    story.given("two products match 'kettle'", stub="search/two_kettles_match")
    names = story.when("the shopper searches for 'kettle' over HTTPS", shop_search.find, "kettle")
    with story.then("both products are listed"):
        assert names.value == ["Kettle 1.7 L", "Travel kettle"]
