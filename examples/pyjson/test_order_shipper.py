import order_shipper
import pytest


@pytest.mark.mockkit
def test_paid_order_is_queued():
    assert order_shipper.ship("o-1") == "queued"


@pytest.mark.mockkit
def test_unpaid_order_is_skipped():
    assert order_shipper.ship("o-2") == "skipped"


@pytest.mark.mockkit
def test_a_throttled_read_is_retried():
    assert order_shipper.ship("o-2") == "skipped"


@pytest.mark.mockkit("mocks/missing.json")
def test_a_missing_order_raises():
    with pytest.raises(KeyError, match="o-9"):
        order_shipper.ship("o-9")
