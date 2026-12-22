"""What the role may do is part of the test: docs/permissions.md."""

import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).parent))
from report import close_order, write_report  # noqa: E402


@pytest.fixture(autouse=True)
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.mark.mockkit("mocks/orders.json")
def test_the_role_is_enough_for_the_report():
    assert write_report("2026-12-22") == 2


@pytest.mark.mockkit("mocks/orders.json")
def test_the_role_does_not_let_the_job_delete_orders():
    with pytest.raises(ClientError, match="not authorized to perform: dynamodb:DeleteItem"):
        close_order("o-1")


@pytest.mark.mockkit("mocks/no_reports.json")
def test_the_job_fails_loudly_when_it_may_not_write():
    with pytest.raises(ClientError, match="AccessDenied"):
        write_report("2026-12-22")
