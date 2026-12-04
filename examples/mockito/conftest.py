"""The refund examples: fake AWS credentials, the table and queue names, the payment service's URL."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture(autouse=True)
def env(monkeypatch, mockkit):
    monkeypatch.setenv("ORDERS_TABLE", "orders")
    monkeypatch.setenv("AUDIT_QUEUE", "https://sqs.ap-southeast-1.amazonaws.com/123456789012/audit")
    monkeypatch.setenv("PAY_URL", mockkit.url)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
