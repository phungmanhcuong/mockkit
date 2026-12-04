import pytest
import shipping


@pytest.mark.mockkit("mocks/booked.json", env={"CARRIER_URL": "{url}"})
def test_book():
    assert shipping.book("o-1", 500) == "in_transit"
