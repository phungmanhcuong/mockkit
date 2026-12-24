import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import overdue  # noqa: E402


@pytest.fixture(autouse=True)
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.mark.mockkit("mocks/many.jsonnet")
def test_all_pages_are_counted():
    assert overdue.open_amount("ann") == {"invoices": 96, "cents": 96_000}


@pytest.mark.mockkit("mocks/many.jsonnet", values={"count": 50})
def test_a_page_that_is_exactly_full():
    assert overdue.open_amount("ann") == {"invoices": 40, "cents": 40_000}
