"""Refunds, checked the Mockito way: the stubs say what the services answer; verify and in_order say how often
and in what order the calls happened."""

import pytest
import refunds


@pytest.mark.mockkit("mocks/refund.json")
def test_a_refund_is_saved_then_paid_once(mockkit):
    assert refunds.refund("o-1", 3000)["status"] == "done"
    mockkit.verify("POST /v1/refunds")  # exactly once
    mockkit.in_order("dynamodb.PutItem", "POST /v1/refunds", "dynamodb.UpdateItem")
    mockkit.verify("sqs.SendMessage", timeout=2, after=0.2)  # sent by another thread, exactly once


@pytest.mark.mockkit("mocks/cancelled.json")
def test_a_cancelled_order_is_not_refunded(mockkit):
    assert refunds.refund("o-2", 3000) == {"status": "skipped"}
    mockkit.verify("POST /v1/refunds", times=0)


def test_one_function_answers_every_order(mockkit):
    totals = {"o-1": 1000, "o-2": 2000, "o-3": 3000, "o-4": 4000}
    mockkit.answer("dynamodb.GetItem", lambda r: {"Item": {"total_cents": totals[r["Key"]["pk"][6:]]}}, plain=True)
    assert refunds.order_summary(list(totals)) == totals
