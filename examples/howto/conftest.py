"""Shared setup for the how-to tests: point the service at the mock server, and use fake AWS credentials
so a unit test can never reach a real account."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture
def env(monkeypatch, mockkit):
    """Names and URLs the service reads. `mockkit.url` is the local HTTP server that serves the `http` stubs."""
    monkeypatch.setenv("INVENTORY_TABLE", "inventory")
    monkeypatch.setenv("TAX_FUNCTION", "tax-calculator")
    monkeypatch.setenv("NOTIFY_FUNCTION", "notify")
    monkeypatch.setenv("SHIPPING_URL", mockkit.url)
    monkeypatch.setenv("SHIPPING_KEY", "test-key")
    monkeypatch.setenv("SEARCH_URL", mockkit.url)
    for name in ("AWS_PROFILE", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    return mockkit
