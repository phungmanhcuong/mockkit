"""Shared setup for the flow examples: the service under test, fake AWS credentials, the mock server's URL."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture(autouse=True)
def service_env(monkeypatch, mockkit):
    monkeypatch.setenv("INVENTORY_TABLE", "inventory")
    monkeypatch.setenv("ORDERS_TABLE", "orders")
    monkeypatch.setenv("PACK_QUEUE", "https://sqs.ap-southeast-1.amazonaws.com/123456789012/pack")
    monkeypatch.setenv("SHIP_QUEUE", "https://sqs.ap-southeast-1.amazonaws.com/123456789012/ship")
    monkeypatch.setenv("CARRIER_URL", mockkit.url)
    monkeypatch.setenv("MAIL_URL", mockkit.url)
    for name in ("AWS_PROFILE", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
