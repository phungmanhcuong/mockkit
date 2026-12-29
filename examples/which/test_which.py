"""One test for each row of docs/which-mock.md."""

import pytest
import paybacks

pytestmark = pytest.mark.mockkit(
    env={
        "PAY_URL": "{url}",
        "RETURNS_QUEUE": "https://sqs.us-east-1.amazonaws.com/123456789012/returns",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
    }
)
ORDER = {"pk": "o-1", "cents": 1990}


def test_the_text_of_a_refund():
    assert paybacks.text(ORDER) == "19.90 for order o-1"


def test_what_the_payment_service_is_asked(mockkit):
    mockkit.stub("POST /v1/refunds", {"json": {"order": "o-1", "cents": 1990}}, {"status": "paid"})
    assert paybacks.refund(ORDER) == "paid"


@pytest.mark.parametrize(
    ("status", "answer", "result"), [(200, {"status": "waiting"}, "waiting"), (422, {}, "declined")]
)
def test_what_its_answer_means(mockkit, status, answer, result):
    mockkit.stub("POST /v1/refunds", response=answer, status=status)
    assert paybacks.refund(ORDER) == result


@pytest.mark.mockkit(moto=["dynamodb"])
def test_the_order_says_that_it_was_refunded(mockkit):
    mockkit.table("orders", ORDER)
    paybacks.note(ORDER, "paid")
    assert mockkit.items("orders") == [{**ORDER, "refund": "paid"}]


def test_the_warehouse_is_told(mockkit):
    mockkit.stub("sqs.SendMessage", {"MessageBody": {"$json": ORDER}}, {"MessageId": "m-1"})
    assert paybacks.tell_warehouse(ORDER) == "m-1"
