"""Shared setup for the story examples: the service under test, fake AWS credentials, the mock server's URL."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "howto"))  # the inventory service the examples test


@pytest.fixture(autouse=True)
def service_env(monkeypatch, mockkit):
    monkeypatch.setenv("INVENTORY_TABLE", "inventory")
    monkeypatch.setenv("TAX_FUNCTION", "tax-calculator")
    monkeypatch.setenv("SHIPPING_URL", mockkit.url)
    monkeypatch.setenv("SHIPPING_KEY", "test-key")
    for name in ("AWS_PROFILE", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
