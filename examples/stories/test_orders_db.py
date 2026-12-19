"""Orders in MySQL on AWS (RDS / Aurora): a driver, the Data API, IAM login and reader endpoints."""

from decimal import Decimal

import pytest
import shop_db

from mockkit.story import feature

pytestmark = feature("Orders database")


@pytest.fixture(autouse=True)
def db_env(monkeypatch, mockkit):
    monkeypatch.setenv("DB_HOST", mockkit.mysql.host)
    monkeypatch.setenv("DB_PORT", str(mockkit.mysql.port))
    monkeypatch.setenv("DB_PASSWORD", "pw")
    monkeypatch.setenv("DB_CLUSTER_ARN", "arn:aws:rds:ap-southeast-1:123456789012:cluster:shop")
    monkeypatch.setenv("DB_SECRET_ARN", "arn:aws:secretsmanager:ap-southeast-1:123456789012:secret:shop-AbCdEf")
    if mockkit.tls:
        monkeypatch.setenv("DB_CA", mockkit.ca_cert)


def test_support_sees_an_order(story):
    """Support looks up order A-1 and sees the customer and the total."""
    story.given("order A-1 (Ann, 19.90) is in the orders table", stub="orders/order_a1_exists")
    order = story.when("support looks up order A-1", shop_db.get_order, "A-1")
    with story.then("support sees Ann and 19.90"):
        assert order.value == {"id": "A-1", "customer": "Ann", "total": Decimal("19.90")}


def test_the_same_order_is_read_through_the_data_api(story):
    """The serverless lookup (RDS Data API, no connection) sees the same order from the same stub."""
    story.given("order A-1 (Ann, 19.90) is in the orders table", stub="orders/order_a1_exists")
    order = story.when("the serverless job looks up order A-1", shop_db.get_order_data_api, "A-1")
    with story.then("it sees Ann and 19.90"):
        assert order.value == {"id": "A-1", "customer": "Ann", "total": "19.90"}


def test_an_order_number_cannot_be_used_twice(story):
    """Placing order A-1 a second time is refused as a duplicate."""
    story.given("order A-1 already exists", stub="orders/order_a1_already_exists")
    placed = story.when("a customer places order A-1 again", shop_db.create_order, "A-1", "Bob", "5.00")
    with story.then("the order is refused as a duplicate"):
        assert placed.raised(shop_db.DuplicateOrder)


def test_a_new_order_is_saved(story):
    """A new order is saved and its row number is returned."""
    story.given("the orders table accepts a new order", stub="orders/new_order_saved_as_7")
    row = story.when("a customer places order B-2", shop_db.create_order, "B-2", "Bob", "5.00")
    with story.then("the order is saved as row 7"):
        assert row.value == 7


@pytest.mark.mockkit(tls=True)
def test_the_service_logs_in_with_an_iam_token(story):
    """The service logs in to an IAM-only Aurora database over TLS, with a token instead of a password."""
    story.given("the database accepts IAM tokens over TLS only", stub="orders/database_accepts_iam_tokens")
    version = story.when("the service connects with an IAM token", shop_db.connect_with_iam_token)
    with story.then("it is connected to Aurora MySQL 8"):
        assert version.value.startswith("8.0.mysql_aurora")


def test_reports_run_on_a_reader(story):
    """Reports find out that their connection is a read-only Aurora replica."""
    story.given("the database endpoint is an Aurora reader", stub="orders/reporting_replica")
    reader = story.when("the report job checks its connection", shop_db.reporting_connection_is_a_reader)
    with story.then("it knows it is on a reader"):
        assert reader.value is True
