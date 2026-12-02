"""Unit tests of examples/app/orders.py: every dependency answered from a JSON file in mocks/."""
from decimal import Decimal

import pytest
from app import orders

pytestmark = pytest.mark.usefixtures("env")


@pytest.fixture
def env(monkeypatch, mockkit):
    monkeypatch.setenv("ORDERS_TABLE", "orders")
    monkeypatch.setenv("PRICING_FUNCTION", "pricing")
    monkeypatch.setenv("PAYMENTS_URL", mockkit.url)
    monkeypatch.setenv("SEARCH_URL", mockkit.url)
    for k in ("AWS_PROFILE", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")       # never real credentials in unit tests
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")


@pytest.mark.mockkit("mocks/order_found.json")
def test_get_order_returns_plain_item():
    item = orders.get_order("o-1")
    assert item == {"pk": "ORDER#o-1", "sk": "META", "customer": "acme", "total": Decimal("12.5"), "status": "NEW"}


@pytest.mark.mockkit("mocks/order_missing.json")
def test_get_order_missing():
    assert orders.get_order("nope") is None


@pytest.mark.mockkit("mocks/order_conflict.json")
def test_duplicate_create_is_conflict():
    with pytest.raises(orders.Conflict):
        orders.create_order("o-1", "acme", Decimal("12.5"))


@pytest.mark.mockkit("mocks/orders_two_pages.json")
def test_query_follows_pages(mockkit):
    assert [i["pk"] for i in orders.orders_of("acme")] == ["ORDER#o-1", "ORDER#o-2"]
    assert len(mockkit.aws.calls) == 2


@pytest.mark.mockkit("mocks/pricing_ok.json")
def test_price_reads_lambda_payload():
    assert orders.price({"id": "o-1"}) == {"total_cents": 1250, "tax_cents": 100}


@pytest.mark.mockkit("mocks/pricing_error.json")
def test_price_function_error():
    with pytest.raises(RuntimeError, match="tax table missing"):
        orders.price({"id": "o-1"})


@pytest.mark.mockkit("mocks/payment_ok.json")
def test_charge_ok(mockkit):
    assert orders.charge("o-1", 1250) == "ch_123"
    assert mockkit.http.calls[0]["json"]["currency"] == "usd"


@pytest.mark.mockkit("mocks/payment_declined.json")
def test_charge_declined():
    with pytest.raises(RuntimeError, match="declined"):
        orders.charge("o-2", 99)


@pytest.mark.mockkit("mocks/search_acme.json")
def test_search_orders_with_opensearch_client():
    assert orders.search_orders("acme") == (2, ["o-1", "o-2"])


@pytest.mark.mockkit("mocks/invoice_textract.json")
def test_invoice_tables_from_simulated_textract():
    tables = orders.invoice_tables(b"%PDF-not-read")
    items = next(t for t in tables if t[0] == ["Description", "Qty", "Unit price", "Amount"])
    assert any("$7,400.00" in row for row in items)
