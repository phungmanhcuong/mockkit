"""Roadmap 1.6 (design L, first part): an RDS IAM token is read, not only pattern-matched. The token format was
read from `aws rds generate-db-auth-token` on 20 Dec 2026 (../conformance-notes/1.6-iam-token.txt): no scheme,
`host:port/?Action=connect&DBUser=<user>&X-Amz-Date=<UTC>&X-Amz-Expires=900&...&X-Amz-Signature=<64 hex>`."""

from datetime import datetime, timedelta, timezone

import pymysql
import pytest

from mockkit import rds
from mockkit.mysql import MysqlMock
from mockkit.rds import iam_token_problem

SIG = "f8d862cd127bc03fc76f1cd9b6f0542cb6c91b8ce26cdeebf3dd751226bd3caf"


def token(user="iam_user", host="mydb.abc123.us-east-1.rds.amazonaws.com", port=3306, age_min=0, expires=900):
    date = (datetime.now(timezone.utc) - timedelta(minutes=age_min)).strftime("%Y%m%dT%H%M%SZ")
    return (
        f"{host}:{port}/?Action=connect&DBUser={user}&X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=x"
        f"&X-Amz-Date={date}&X-Amz-Expires={expires}&X-Amz-SignedHeaders=host&X-Amz-Signature={SIG}"
    )


def test_a_fresh_token_for_the_right_user_is_accepted():
    assert iam_token_problem(token(), "iam_user", {}) is None


@pytest.mark.parametrize(
    "tok,want",
    [
        (token(user="other"), "DBUser 'other'"),
        (token(age_min=16), "expired"),
        (token(age_min=-24 * 60), "in the future"),  # made when the run starts, read when it gets here
        (token().replace("Action=connect", "Action=other"), "Action"),
        (token().replace(SIG, "abc"), "Signature"),
        ("plain", "not an RDS IAM token"),
    ],
)
def test_a_bad_token_is_refused_with_the_reason(tok, want):
    problem = iam_token_problem(tok, "iam_user", {})
    assert problem and want in problem


def test_host_and_port_are_checked_when_the_user_names_them():
    cfg = {"host": "mydb.abc123.us-east-1.rds.amazonaws.com", "port": 3306}
    assert iam_token_problem(token(), "iam_user", cfg) is None
    assert "host" in iam_token_problem(token(host="other.example.com"), "iam_user", cfg)
    assert "port" in iam_token_problem(token(port=3307), "iam_user", cfg)


def test_the_server_refuses_a_token_for_another_user_or_an_old_one():
    users = {"iam_user": rds.iam_user(host="mydb.abc123.us-east-1.rds.amazonaws.com", port=3306)}
    with MysqlMock([], tls=True, require_tls=True, users=users) as m:
        pymysql.connect(host=m.host, port=m.port, user="iam_user", password=token(), ssl_ca=m.ca_cert).close()
        for bad in (token(user="other"), token(age_min=16), token(host="elsewhere.example.com")):
            with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
                pymysql.connect(host=m.host, port=m.port, user="iam_user", password=bad, ssl_ca=m.ca_cert)
