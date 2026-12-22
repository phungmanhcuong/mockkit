"""Orders in MySQL on AWS: a driver (PyMySQL) against an RDS / Aurora endpoint, IAM tokens, and the Data API."""

import os

import boto3
import pymysql

REGION = "ap-southeast-1"


class DuplicateOrder(Exception):
    pass


def _connect(**extra):
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        user="app",
        password=os.environ.get("DB_PASSWORD", ""),
        database="shop",
        **extra,
    )


def get_order(order_id: str) -> dict | None:
    with _connect(cursorclass=pymysql.cursors.DictCursor) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, customer, total FROM orders WHERE id = %s", (order_id,))
        return cur.fetchone()


def create_order(order_id: str, customer: str, total: str) -> int:
    with _connect() as conn, conn.cursor() as cur:
        try:
            cur.execute("INSERT INTO orders (id, customer, total) VALUES (%s, %s, %s)", (order_id, customer, total))
        except pymysql.err.IntegrityError as e:
            if e.args[0] == 1062:
                raise DuplicateOrder(order_id) from e
            raise
        conn.commit()
        return int(cur.lastrowid)


def get_order_data_api(order_id: str) -> dict | None:
    """The same lookup through the RDS Data API (no connection, no driver)."""
    r = boto3.client("rds-data", region_name=REGION).execute_statement(
        resourceArn=os.environ["DB_CLUSTER_ARN"],
        secretArn=os.environ["DB_SECRET_ARN"],
        sql="SELECT id, customer, total FROM orders WHERE id = :id",
        parameters=[{"name": "id", "value": {"stringValue": order_id}}],
        includeResultMetadata=True,
    )
    names = [c["name"] for c in r["columnMetadata"]]
    rows = [[next(iter(f.values())) for f in rec] for rec in r["records"]]
    return dict(zip(names, rows[0], strict=True)) if rows else None


def connect_with_iam_token() -> str:
    """Log in with an IAM auth token over TLS (as RDS requires); returns the server's version."""
    host, port = os.environ["DB_HOST"], int(os.environ["DB_PORT"])
    token = boto3.client("rds", region_name=REGION).generate_db_auth_token(host, port, "app")
    with pymysql.connect(host=host, port=port, user="app", password=token, ssl_ca=os.environ["DB_CA"]) as conn:
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        return str(cur.fetchone()[0])


def reporting_connection_is_a_reader() -> bool:
    """Reports must run on an Aurora reader: `innodb_read_only` is 1 there."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT @@innodb_read_only")
        return bool(cur.fetchone()[0])
