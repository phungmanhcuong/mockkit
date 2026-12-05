import orders


def test_ship():
    assert orders.ship("o-1") == "queued"


def test_unpaid_order_is_skipped():
    assert orders.ship("o-2") == "skipped"
