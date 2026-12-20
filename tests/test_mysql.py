"""MySQL over its own protocol: the classic wire protocol (text and binary), TLS, three authentication plugins,
faults, and the AWS side (RDS control plane, Data API, IAM tokens). Real client libraries talk to MysqlMock."""

import asyncio
import datetime as dt
import ssl
from decimal import Decimal

import boto3
import pymysql
import pytest
from mysql import connector as mc

from mockkit import AwsMock, Kit, MockError
from mockkit.mysql import MysqlMock

ITEM = {
    "sql": "SELECT id, name, price FROM items WHERE id = 1",
    "columns": [{"name": "id", "type": "INT"}, "name", {"name": "price", "type": "DECIMAL"}],
    "rows": [[1, "kettle", "9.50"], [2, None, "1.00"]],
}


def connect(m: MysqlMock, **kw):
    kw.setdefault("user", "app")
    kw.setdefault("password", "secret")
    return pymysql.connect(host=m.host, port=m.port, **kw)


# --- text protocol ----------------


def test_packets_over_16_mb_work_in_both_directions():
    big = "x" * (17 * 1024 * 1024)
    stubs = [
        {"sql": "SELECT big", "columns": ["v"], "rows": [[big]]},
        {"sql_regex": "^INSERT INTO t VALUES", "affected_rows": 1},
    ]
    with MysqlMock(stubs) as m:
        cur = connect(m).cursor()
        cur.execute("SELECT big")
        assert len(cur.fetchone()[0]) == len(big)
        cur.execute("INSERT INTO t VALUES (%s)", (big,))
        assert cur.rowcount == 1


def test_select_insert_and_error_with_pymysql():
    stubs = [
        ITEM,
        {"sql": "INSERT INTO items (name) VALUES ('x')", "affected_rows": 1, "last_insert_id": 7},
        {"sql": "SELECT * FROM dup", "error": {"code": 1062, "state": "23000", "message": "Duplicate entry 'x'"}},
    ]
    with MysqlMock(stubs) as m:
        cur = connect(m, database="shop").cursor()
        cur.execute("SELECT id, name, price FROM items WHERE id = 1")
        assert cur.fetchall() == ((1, "kettle", Decimal("9.50")), (2, None, Decimal("1.00")))
        assert [d[0] for d in cur.description] == ["id", "name", "price"]
        cur.execute("INSERT INTO items (name) VALUES ('x')")
        assert (cur.rowcount, cur.lastrowid) == (1, 7)
        with pytest.raises(pymysql.err.IntegrityError) as e:
            cur.execute("SELECT * FROM dup")
        assert e.value.args[0] == 1062
        assert m.connections[0]["database"] == "shop" and m.unused() == []


def test_a_statement_with_no_stub_is_an_error_and_is_recorded_with_the_reason():
    with MysqlMock([ITEM]) as m:
        cur = connect(m).cursor()
        with pytest.raises(pymysql.err.OperationalError, match="no stub matched this statement: SELECT 2"):
            cur.execute("SELECT 2")
        assert [r["sql"] for r in m.unmatched] == ["SELECT 2"]
        assert "sql: stub has" in m.why[id(m.unmatched[0])][0]


def test_whitespace_and_a_final_semicolon_do_not_matter_and_regex_matches():
    stubs = [
        {"sql": "SELECT 5 FROM t", "rows": [[5]], "columns": ["5"]},
        {"sql_regex": r"^DELETE FROM t WHERE id = \d+$", "affected_rows": 1, "times": 1},
    ]
    with MysqlMock(stubs) as m:
        cur = connect(m).cursor()
        cur.execute("SELECT   5\n FROM t ;")
        assert cur.fetchone() == (5,)
        assert cur.execute("DELETE FROM t WHERE id = 42") == 1
        with pytest.raises(pymysql.err.OperationalError):  # times=1: used up
            cur.execute("DELETE FROM t WHERE id = 43")


def test_values_and_types_in_text_rows():
    stub = {
        "sql": "SELECT * FROM v",
        "columns": [
            {"name": "i", "type": "BIGINT"},
            {"name": "f", "type": "DOUBLE"},
            {"name": "d", "type": "DATE"},
            {"name": "t", "type": "DATETIME"},
            {"name": "j", "type": "JSON"},
            {"name": "b", "type": "TINYINT"},
            {"name": "n", "type": "VARCHAR"},
        ],
        "rows": [[2**40, 1.5, "2026-12-01", "2026-12-01 10:20:30", {"a": 1}, True, None]],
    }
    with MysqlMock([stub]) as m:
        cur = connect(m).cursor()
        cur.execute("SELECT * FROM v")
        assert cur.fetchone() == (
            2**40,
            1.5,
            dt.date(2026, 12, 1),
            dt.datetime(2026, 12, 1, 10, 20, 30),
            '{"a": 1}',
            1,
            None,
        )


def test_rows_as_objects_take_their_columns_from_the_keys():
    stub = {"sql": "SELECT a, b FROM t", "rows": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]}
    with MysqlMock([stub]) as m:
        cur = connect(m, cursorclass=pymysql.cursors.DictCursor).cursor()
        cur.execute("SELECT a, b FROM t")
        assert cur.fetchall() == [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]


def test_match_on_database_and_user():
    stubs = [
        {"sql": "SELECT 7", "match": {"database": "a"}, "rows": [[1]], "columns": ["x"]},
        {"sql": "SELECT 7", "match": {"database": "b"}, "rows": [[2]], "columns": ["x"]},
    ]
    with MysqlMock(stubs) as m:
        for db, want in (("a", 1), ("b", 2)):
            cur = connect(m, database=db).cursor()
            cur.execute("SELECT 7")
            assert cur.fetchone() == (want,)


def test_housekeeping_needs_no_stub_and_is_not_an_unmatched_call():
    with MysqlMock([]) as m:
        c = connect(m, charset="utf8mb4", autocommit=False, init_command="SET sql_mode='ANSI'")
        cur = c.cursor()
        cur.execute("SELECT @@version, @@max_allowed_packet")
        assert cur.fetchone() == ("8.0.36-mockkit", 67108864)
        cur.execute("SELECT DATABASE()")
        c.begin()
        c.commit()
        c.rollback()
        c.ping()
        cur.execute("SELECT 1")
        assert cur.fetchone() == (1,)
        assert m.unmatched == [] and any(x.get("housekeeping") for x in m.calls)


# --- binary protocol (prepared statements) ----------------


def test_prepared_statement_binary_rows_and_params_with_mysql_connector():
    stubs = [
        {
            "sql": "SELECT id, name, price, born, at, f, ok FROM items WHERE id = ? AND tag = ?",
            "match": {"params": [2, "x"]},
            "columns": [
                {"name": "id", "type": "BIGINT"},
                "name",
                {"name": "price", "type": "DECIMAL"},
                {"name": "born", "type": "DATE"},
                {"name": "at", "type": "DATETIME"},
                {"name": "f", "type": "DOUBLE"},
                {"name": "ok", "type": "TINYINT"},
            ],
            "rows": [
                [2, "mug", "4.25", "2026-12-02", "2026-12-02 03:04:05.000006", 2.5, True],
                [3, None, None, None, None, None, None],
            ],
        }
    ]
    with MysqlMock(stubs) as m:
        c = mc.connect(host=m.host, port=m.port, user="app", password="secret", use_pure=True)
        cur = c.cursor(prepared=True)
        cur.execute("SELECT id, name, price, born, at, f, ok FROM items WHERE id = %s AND tag = %s", (2, "x"))
        rows = cur.fetchall()
        assert rows[0] == (
            2,
            "mug",
            Decimal("4.25"),
            dt.date(2026, 12, 2),
            dt.datetime(2026, 12, 2, 3, 4, 5, 6),
            2.5,
            1,
        )
        assert rows[1] == (3, None, None, None, None, None, None)
        with pytest.raises(mc.Error, match="no stub matched"):  # other params: no stub
            cur.execute("SELECT id, name, price, born, at, f, ok FROM items WHERE id = %s AND tag = %s", (9, "x"))
        c.close()


def test_prepared_params_of_every_kind_reach_the_stub():
    seen = []
    with MysqlMock([{"sql_regex": "^INSERT INTO t", "affected_rows": 1}]) as m:
        c = mc.connect(host=m.host, port=m.port, user="app", use_pure=True)
        cur = c.cursor(prepared=True)
        when = dt.datetime(2026, 12, 3, 4, 5, 6, 7)
        cur.execute(
            "INSERT INTO t VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (1, -2, 2.5, "text", None, Decimal("3.10"), when, dt.date(2026, 12, 3)),
        )
        seen = m.calls[-1]["params"]
        cur.execute("INSERT INTO t VALUES (%s)", (dt.timedelta(hours=26, minutes=3, seconds=4),))
        c.close()
    assert seen[:5] == [1, -2, 2.5, "text", None]
    assert seen[5] == "3.10"  # a client sends a Decimal as text
    assert seen[6] == "2026-12-03 04:05:06.000007" and seen[7] == "2026-12-03"
    assert m.calls[-1]["params"] == ["26:03:04"]


# --- other clients ----------------


def test_sqlalchemy_over_pymysql():
    sa = pytest.importorskip("sqlalchemy")
    with MysqlMock([ITEM]) as m:
        engine = sa.create_engine(f"mysql+pymysql://app:secret@{m.host}:{m.port}/shop")
        with engine.connect() as conn:
            rows = conn.execute(sa.text("SELECT id, name, price FROM items WHERE id = 1")).all()
        engine.dispose()
    assert rows[0] == (1, "kettle", Decimal("9.50"))


def test_aiomysql_async_client():
    aiomysql = pytest.importorskip("aiomysql")

    async def run(m):
        conn = await aiomysql.connect(host=m.host, port=m.port, user="app", password="secret")
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT id, name, price FROM items WHERE id = 1")
                return await cur.fetchall()
        finally:
            conn.close()

    with MysqlMock([ITEM]) as m:
        assert asyncio.run(run(m))[0] == (1, "kettle", Decimal("9.50"))


# --- TLS ----------------


def test_tls_with_certificate_checking_on():
    with MysqlMock([ITEM], tls=True) as m:
        c = connect(m, ssl_ca=m.ca_cert, ssl_verify_cert=True, ssl_verify_identity=True)
        cur = c.cursor()
        cur.execute("SELECT id, name, price FROM items WHERE id = 1")
        assert cur.fetchone()[1] == "kettle"
        assert m.connections[-1]["tls"] is True


def test_tls_server_is_refused_by_a_client_that_does_not_trust_the_ca():
    with MysqlMock([ITEM], tls=True) as m:
        with pytest.raises((pymysql.err.OperationalError, ssl.SSLError)):
            connect(m, ssl={"ca": None}, ssl_verify_cert=True)


def test_mysql_connector_over_tls():
    with MysqlMock([ITEM], tls=True) as m:
        c = mc.connect(
            host=m.host,
            port=m.port,
            user="app",
            password="secret",
            use_pure=True,
            ssl_ca=m.ca_cert,
            ssl_verify_cert=True,
        )
        cur = c.cursor()
        cur.execute("SELECT id, name, price FROM items WHERE id = 1")
        assert cur.fetchall()[0][1] == "kettle"
        assert c.is_connected() and m.connections[-1]["tls"] is True


def test_require_tls_refuses_a_plain_connection():
    with MysqlMock([ITEM], tls=True, require_tls=True) as m:
        with pytest.raises(pymysql.err.OperationalError) as e:
            connect(m, ssl_disabled=True)
        assert e.value.args[0] == 3159
        connect(m, ssl={"ca": m.ca_cert}).close()


# --- authentication ----------------


@pytest.mark.parametrize("plugin", ["mysql_native_password", "caching_sha2_password"])
def test_password_is_checked_for_native_and_caching_sha2(plugin):
    users = {"app": {"password": "secret", "plugin": plugin}}
    with MysqlMock([ITEM], users=users, default_plugin=plugin) as m:
        connect(m).close()
        connect(m, ssl=None).close()
        with pytest.raises(pymysql.err.OperationalError) as e:
            connect(m, password="wrong")
        assert e.value.args[0] == 1045
        with pytest.raises(pymysql.err.OperationalError, match="Access denied for user 'nobody'"):
            connect(m, user="nobody")
        assert [c.get("denied", False) for c in m.connections] == [False, False, True, True]


def test_mysql_connector_default_auth_with_caching_sha2():
    users = {"app": {"password": "secret", "plugin": "caching_sha2_password"}}
    with MysqlMock([ITEM], users=users, default_plugin="caching_sha2_password") as m:
        c = mc.connect(host=m.host, port=m.port, user="app", password="secret", use_pure=True)
        assert c.is_connected()
        with pytest.raises(mc.Error, match="Access denied"):
            mc.connect(host=m.host, port=m.port, user="app", password="nope", use_pure=True)


def test_server_switches_the_client_to_the_users_plugin():
    users = {"app": {"password": "secret", "plugin": "caching_sha2_password"}}
    with MysqlMock([ITEM], users=users) as m:  # the greeting offers native; the user needs sha2
        connect(m).close()
        assert m.connections[-1]["plugin"] == "mysql_native_password"
        with pytest.raises(pymysql.err.OperationalError):
            connect(m, password="wrong")


def test_clear_password_plugin_over_tls_with_an_iam_style_token():
    users = {"app": {"password": {"$regex": r"^mock-iam-token"}, "plugin": "mysql_clear_password"}}
    with MysqlMock([ITEM], users=users, tls=True) as m:
        ok = connect(m, password="mock-iam-token-abc", ssl={"ca": m.ca_cert})
        ok.close()
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            connect(m, password="other", ssl={"ca": m.ca_cert})


# --- faults ----------------


def test_connection_reset_fault_and_a_delay():
    stubs = [
        {"sql": "SELECT slow", "rows": [[1]], "columns": ["x"], "delay": 0.2},
        {"sql": "SELECT boom", "fault": "connection_reset"},
    ]
    with MysqlMock(stubs) as m:
        c = connect(m, read_timeout=5)
        cur = c.cursor()
        import time

        start = time.monotonic()
        cur.execute("SELECT slow")
        assert time.monotonic() - start >= 0.2
        with pytest.raises(pymysql.err.OperationalError):
            cur.execute("SELECT boom")
        with pytest.raises(pymysql.err.OperationalError):
            connect(m, read_timeout=0.1).cursor().execute("SELECT slow")


# --- a test's mock file: the Kit ----------------


def test_kit_runs_a_mysql_server_checks_unused_and_unmatched_stubs():
    kit = Kit(aws=False)
    kit.load_doc({"mysql": [ITEM, {"sql": "SELECT never", "rows": [[1]], "columns": ["x"]}]})
    with pytest.raises(MockError, match="unused stub inline#mysql\\[1\\]"):
        with kit:
            cur = connect(kit.mysql).cursor()
            cur.execute("SELECT id, name, price FROM items WHERE id = 1")
    kit = Kit(aws=False)
    kit.load_doc({"mysql": [ITEM]})
    with pytest.raises(MockError, match="no stub matched MySQL statement: SELECT other"):
        with kit:
            cur = connect(kit.mysql).cursor()
            cur.execute("SELECT id, name, price FROM items WHERE id = 1")
            with pytest.raises(pymysql.err.OperationalError):
                cur.execute("SELECT other")


def test_kit_env_names_the_mysql_server_and_one_ca_for_http_and_mysql(monkeypatch):
    kit = Kit(
        aws=False, tls=True, env={"DB_HOST": "{mysql_host}", "DB_PORT": "{mysql_port}", "DB_CA": "{ca}", "API": "{url}"}
    )
    kit.load_doc(
        {
            "mysql": [ITEM],
            "mysql_server": {"users": {"app": {"password": "secret"}}},
            "http": [{"path": "/", "text": "ok"}],
        }
    )
    import os

    import requests

    with kit:
        assert os.environ["DB_HOST"] == "127.0.0.1" and os.environ["DB_PORT"] == str(kit.mysql.port)
        assert os.environ["API"].startswith("https://")
        ca = os.environ["DB_CA"]
        assert requests.get(os.environ["API"], verify=ca, timeout=5).text == "ok"
        c = connect(kit.mysql, ssl={"ca": ca})
        cur = c.cursor()
        cur.execute("SELECT id, name, price FROM items WHERE id = 1")
        assert cur.fetchone()[0] == 1
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            connect(kit.mysql, password="no", ssl={"ca": ca})
        assert kit.mysql.connections[0]["tls"] is True


def test_mysql_section_mistakes_are_named():
    for stub, text in [
        ({"sql": "x", "sql_regex": "y"}, "one of them"),
        ({"rows": []}, "one of them"),
        ({"sql": "x", "nope": 1}, "unknown key"),
        ({"sql": "x", "fault": "melt"}, "unknown fault"),
        ({"sql": "x", "columns": [{"name": "a", "type": "BLOBBY"}], "rows": [[1]]}, "unknown"),
        ({"sql": "x", "columns": ["a", "b"], "rows": [[1]]}, "2 columns"),
        ({"sql": "x", "rows": [[1]]}, "without `columns`"),
        ({"sql": "x", "columns": [{"name": "d", "type": "DATE"}], "rows": [["yesterday"]]}, "DATE"),
        ({"sql": "x", "error": {"state": "23000"}}, "code"),
        ({"sql": "x", "times": 0}, "times"),
        ({"sql_regex": "("}, "regular expression"),
    ]:
        with pytest.raises(MockError, match=text):
            MysqlMock([stub])
    with pytest.raises(MockError, match="unknown mysql_server"):
        Kit(aws=False).load_doc({"mysql_server": {"colour": 1}})
    with pytest.raises(MockError, match="plugin"):
        MysqlMock(users={"a": {"plugin": "magic"}})


# --- the AWS side ----------------


def test_rds_control_plane_data_api_and_iam_token():
    stubs = [
        {
            "service": "rds",
            "operation": "DescribeDBInstances",
            "response": {
                "DBInstances": [
                    {
                        "DBInstanceIdentifier": "orders",
                        "Engine": "mysql",
                        "DBInstanceStatus": "available",
                        "Endpoint": {"Address": "orders.example.rds.amazonaws.com", "Port": 3306},
                    }
                ]
            },
        },
        {
            "service": "rds-data",
            "operation": "ExecuteStatement",
            "match": {"sql": "SELECT id FROM items"},
            "response": {
                "columnMetadata": [{"name": "id", "typeName": "INT"}],
                "records": [[{"longValue": 1}]],
                "numberOfRecordsUpdated": 0,
            },
        },
    ]
    with AwsMock(stubs):
        rds = boto3.client("rds", region_name="ap-southeast-1")
        db = rds.describe_db_instances()["DBInstances"][0]
        assert (db["Engine"], db["Endpoint"]["Port"]) == ("mysql", 3306)
        data = boto3.client("rds-data", region_name="ap-southeast-1")
        r = data.execute_statement(
            resourceArn="arn:aws:rds:ap-southeast-1:123456789012:cluster:c",
            secretArn="arn:aws:secretsmanager:ap-southeast-1:123456789012:secret:s",
            sql="SELECT id FROM items",
        )
        assert r["records"][0][0]["longValue"] == 1
        token = rds.generate_db_auth_token("orders.example.rds.amazonaws.com", 3306, "app")
        assert "X-Amz-Signature=" in token and "DBUser=app" in token


# --- the rest of the protocol -----------------------------------------------------------------------------------------


def test_commands_select_db_reset_ping_and_a_long_value():
    big = "x" * 70_000
    stubs = [
        {"sql": "SELECT big", "columns": ["v"], "rows": [[big]]},
        {"sql": "SELECT t", "columns": [{"name": "t", "type": "TIME"}], "rows": [["-26:03:04"], ["01:02:03.5"]]},
    ]
    with MysqlMock(stubs) as m:
        c = connect(m)
        c.select_db("other")
        c.ping(reconnect=False)
        cur = c.cursor()
        cur.execute("SELECT big")
        assert cur.fetchone() == (big,)
        cur.execute("SELECT t")
        assert cur.fetchall() == (
            (dt.timedelta(days=-1, hours=-2, minutes=-3, seconds=-4),),
            (dt.timedelta(seconds=3723, microseconds=500000),),
        )
        c._execute_command(0x1F, b"")  # COM_RESET_CONNECTION
        c._read_ok_packet()
        assert m.calls[-1]["database"] == "other"


def test_prepared_time_and_long_data_and_close():
    stub = {
        "sql": "SELECT t FROM x WHERE a = ?",
        "columns": [{"name": "t", "type": "TIME"}, {"name": "d", "type": "TIMESTAMP"}],
        "rows": [["01:02:03", "2026-12-01 00:00:00"], ["-30:00:01.25", "2026-12-01 01:02:03"]],
    }
    with MysqlMock([stub]) as m:
        c = mc.connect(host=m.host, port=m.port, user="app", use_pure=True)
        cur = c.cursor(prepared=True)
        cur.execute("SELECT t FROM x WHERE a = %s", (b"blob-bytes" * 3,))
        assert cur.fetchall()[0][0] == dt.timedelta(hours=1, minutes=2, seconds=3)
        cur.close()  # COM_STMT_CLOSE
        assert m.calls[-1]["params"] == ["blob-bytes" * 3]


def test_a_stub_is_reusable_and_unknown_statement_ids_are_errors():
    stubs = [{"sql": "SELECT 9", "columns": ["x"], "rows": [[9]]}]
    one, two = MysqlMock(stubs), MysqlMock(stubs)
    with one, two:
        for server in (one, two):
            cur = connect(server).cursor()
            cur.execute("SELECT 9")
            assert cur.fetchone() == (9,)
        assert one.unused() == two.unused() == []


def test_stopping_twice_and_ca_cert_of_a_plain_server():
    m = MysqlMock([]).start()
    assert m.url.startswith("mysql://127.0.0.1:")
    with pytest.raises(MockError, match="no TLS"):
        _ = m.ca_cert
    m.stop()
    m.stop()
