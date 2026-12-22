"""Shared setup: the service under test, fake AWS credentials, the two tables."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture(autouse=True)
def service_env(monkeypatch):
    monkeypatch.setenv("ORDERS_TABLE", "orders")
    monkeypatch.setenv("SALES_TABLE", "sales")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def tables(mockkit):
    mockkit.table("orders", stream=True)
    return mockkit.table("sales")
