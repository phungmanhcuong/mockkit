"""Roadmap 5.3 (design L): the state a driver can observe without SQL being run. Transaction flags, a missing commit,
the reader role, failover, faults at connect / in a result set / on an idle connection, IAM tokens and the clock.
The four planted bugs of the design are at the end: each has the buggy and the fixed code."""

import asyncio
import time

import aiomysql
import boto3
import pymysql
import pytest
import sqlalchemy as sa
from mysql import connector as mc

from mockkit import Kit, MockError, rds
from mockkit.mysql import MysqlMock

INSERT = {"sql": "INSERT INTO orders (id) VALUES (1)", "affected_rows": 1, "last_insert_id": 1}
UPDATE = {"sql": "UPDATE stock SET n = n - 1", "affected_rows": 1, "lenient": True}
SELECT = {"sql": "SELECT id FROM orders", "columns": ["id"], "rows": [[1], [2], [3]], "lenient": True}
STUBS = [INSERT, UPDATE, SELECT]


def connect(m, **kw):
    kw.setdefault("user", "app")
    return pymysql.connect(host=m.host, port=m.port, **kw)


def connector(m, **kw):
    kw.setdefault("use_pure", True)
    return mc.connect(host=m.host, port=m.port, user="app", **kw)


def in_transaction(conn) -> bool:
    return bool(conn.server_status & 0x0001)


# --- session flags ----------------


def test_the_autocommit_flag_follows_set_autocommit():
    with MysqlMock([]) as m:
        conn = connect(m)  # PyMySQL's default is autocommit off
        assert conn.get_autocommit() is False
        conn.autocommit(True)
        assert conn.get_autocommit() is True
        cur = conn.cursor()
        cur.execute("SET SESSION autocommit = OFF")
        assert conn.get_autocommit() is False
        cur.execute("SELECT @@autocommit")
        assert cur.fetchone() == (0,)
        cur.execute("SET time_zone = '+00:00', autocommit = 1")
        assert conn.get_autocommit() is True


@pytest.mark.parametrize("start", ["BEGIN", "BEGIN WORK", "START TRANSACTION", "START TRANSACTION READ WRITE"])
@pytest.mark.parametrize("end", ["COMMIT", "ROLLBACK", "COMMIT WORK", "CREATE TABLE t (a INT)"])
def test_the_transaction_flag_follows_begin_commit_rollback_and_ddl(start, end):
    with MysqlMock([{"sql": "CREATE TABLE t (a INT)"}]) as m:
        conn = connect(m, autocommit=True)
        cur = conn.cursor()
        assert not in_transaction(conn)
        cur.execute(start)
        assert in_transaction(conn)
        cur.execute(end)
        assert not in_transaction(conn)


def test_a_chained_commit_starts_the_next_transaction_and_a_savepoint_ends_none():
    with MysqlMock([]) as m:
        conn = connect(m, autocommit=True)
        cur = conn.cursor()
        for sql, flag in [("BEGIN", True), ("SAVEPOINT a", True), ("ROLLBACK TO SAVEPOINT a", True),
                          ("RELEASE SAVEPOINT a", True), ("COMMIT AND CHAIN", True), ("ROLLBACK", False)]:  # fmt: skip
            cur.execute(sql)
            assert in_transaction(conn) is flag, sql


@pytest.mark.parametrize("prepared", [False, True])
def test_mysql_connector_sees_the_transaction_for_text_and_prepared_statements(prepared):
    with MysqlMock(STUBS) as m:
        conn = connector(m)
        conn.autocommit = True
        assert conn.autocommit is True and conn.in_transaction is False
        conn.start_transaction()
        cur = conn.cursor(prepared=prepared)
        cur.execute(INSERT["sql"])
        assert conn.in_transaction is True
        cur.execute(SELECT["sql"])
        cur.fetchall()
        assert conn.in_transaction is True  # the end packet of a result set carries the flags too
        conn.commit()
        assert conn.in_transaction is False
        conn.autocommit = False
        assert conn.autocommit is False
        cur.execute(SELECT["sql"])  # with autocommit off, reading a table opens a transaction
        cur.fetchall()
        assert conn.in_transaction is True
        conn.cmd_reset_connection()
        assert conn.in_transaction is False


def test_a_read_only_transaction_refuses_a_write():
    with MysqlMock([{**INSERT, "lenient": True}]) as m:
        cur = connect(m).cursor()
        cur.execute("START TRANSACTION READ ONLY")
        with pytest.raises(pymysql.err.Error) as e:
            cur.execute(INSERT["sql"])
        assert e.value.args == (1792, "Cannot execute statement in a READ ONLY transaction.")


# --- what was committed ----------------


def test_a_rolled_back_write_is_told_from_a_committed_one():
    with MysqlMock(STUBS) as m:
        conn = connect(m)
        cur = conn.cursor()
        cur.execute(INSERT["sql"])
        assert m.committed == [] and m.calls[-1]["outcome"] == "open"
        conn.rollback()
        assert (m.committed, m.rolled_back) == ([], [INSERT["sql"]])
        cur.execute(UPDATE["sql"])
        conn.commit()
        assert m.committed == [UPDATE["sql"]]
        conn.autocommit(True)
        cur.execute(INSERT["sql"])
        assert m.committed == [UPDATE["sql"], INSERT["sql"]]
        assert m.missing_commits() == []


def test_rollback_to_a_savepoint_undoes_only_what_came_after_it():
    with MysqlMock(STUBS) as m:
        engine = sa.create_engine(f"mysql+pymysql://app@{m.host}:{m.port}/shop")
        with engine.begin() as conn:
            conn.execute(sa.text(INSERT["sql"]))
            nested = conn.begin_nested()
            conn.execute(sa.text(UPDATE["sql"]))
            nested.rollback()
        engine.dispose()
        assert (m.committed, m.rolled_back) == ([INSERT["sql"]], [UPDATE["sql"]])


def test_ddl_commits_the_open_writes_even_when_it_fails():
    stubs = [INSERT, {"sql": "DROP TABLE old", "error": {"code": 1051, "message": "Unknown table 'shop.old'"}}]
    with MysqlMock(stubs) as m:
        cur = connect(m).cursor()
        cur.execute(INSERT["sql"])
        with pytest.raises(pymysql.err.Error):
            cur.execute("DROP TABLE old")
        assert m.committed == [INSERT["sql"]]


def test_a_deadlock_rolls_the_transaction_back_and_a_lock_timeout_does_not():
    for code, open_after in ((1213, False), (1205, True)):
        stubs = [INSERT, {"sql": "UPDATE stock SET n = 0", "error": {"code": code, "message": "x"}}]
        with MysqlMock(stubs) as m:
            conn = connect(m)
            cur = conn.cursor()
            cur.execute(INSERT["sql"])
            with pytest.raises(pymysql.err.OperationalError):
                cur.execute("UPDATE stock SET n = 0")
            conn.ping(reconnect=False)
            assert in_transaction(conn) is open_after
            assert m.rolled_back == ([] if open_after else [INSERT["sql"]])


# --- the reader role ----------------


@pytest.mark.parametrize(
    "sql",
    ["INSERT INTO orders (id) VALUES (1)", "UPDATE a SET b = 1", "/* app */ DELETE FROM a", "CREATE TABLE t (a INT)",
     "WITH x AS (SELECT 1) UPDATE a SET b = (SELECT 1 FROM x)", "TRUNCATE TABLE a"],
)  # fmt: skip
def test_a_reader_refuses_a_write_with_1290(sql):
    with MysqlMock([{"sql_regex": ".", "lenient": True}], flavor="aurora", role="reader") as m:
        conn = connect(m)
        with pytest.raises(pymysql.err.OperationalError) as e:
            conn.cursor().execute(sql)
        assert e.value.args[0] == 1290 and "--read-only option" in e.value.args[1]
        assert m.calls[-1]["refused"] == 1290 and m.unmatched == [] and m.missing_commits() == []


@pytest.mark.parametrize("sql", ["SELECT id FROM orders", "WITH x AS (SELECT 'update') SELECT id FROM x"])
def test_a_reader_answers_reads(sql):
    with MysqlMock([{"sql": sql, "columns": ["id"], "rows": [[1]]}], role="reader") as m:
        assert connect(m).cursor().execute(sql) == 1


def test_a_stub_with_an_error_wins_over_the_readers_own_refusal():
    stub = {"sql": "DELETE FROM a", "error": {"code": 1836, "message": "Running in read-only mode"}}
    with MysqlMock([stub], role="reader") as m:
        with pytest.raises(pymysql.err.Error) as e:
            connect(m).cursor().execute("DELETE FROM a")
        assert e.value.args[0] == 1836


# --- failover ----------------

WHO = "SELECT @@aurora_server_id, @@innodb_read_only"


def ask(server) -> tuple:
    cur = connect(server).cursor()
    cur.execute(WHO)
    return cur.fetchone()


def test_failover_swaps_the_roles_and_closes_live_connections():
    with MysqlMock(STUBS, flavor="aurora", instance_id="orders-1", reader_instance_id="orders-2") as m:
        assert m.port != m.reader.port
        assert (ask(m), ask(m.reader)) == (("orders-1", 0), ("orders-2", 1))
        old, report = connect(m), connect(m.reader)
        old.cursor().execute(INSERT["sql"])
        m.failover()
        for conn in (old, report):
            with pytest.raises(pymysql.err.OperationalError) as e:
                conn.cursor().execute(SELECT["sql"])
            assert e.value.args[0] in (2006, 2013)
        assert m.rolled_back == [INSERT["sql"]] and m.missing_commits() == []  # the server ended it, not the code
        assert (ask(m), ask(m.reader)) == (("orders-1", 1), ("orders-2", 0))
        assert (m.role, m.reader.role) == ("reader", "writer")
        m.failover()
        assert ask(m) == ("orders-1", 0)


def test_the_two_endpoints_are_placeholders_and_share_the_stubs(monkeypatch):
    env = {"W": "{mysql_host}:{mysql_port}", "R": "{mysql_reader_host}:{mysql_reader_port}", "U": "{mysql_reader_url}"}
    kit = Kit(env=env)
    db = rds.db_instance("orders-2", host="{mysql_reader_host}", port="{mysql_reader_port}")
    kit.load_doc({"mysql": [INSERT, SELECT], "aws": [rds.describe_instances_stub(db)]})
    import os

    with kit:
        assert os.environ["W"] == f"127.0.0.1:{kit.mysql.port}"
        assert os.environ["R"] == f"127.0.0.1:{kit.mysql.reader.port}"
        assert os.environ["U"] == kit.mysql.reader.url
        found = boto3.client("rds", region_name="us-east-1").describe_db_instances()["DBInstances"][0]["Endpoint"]
        assert found["Port"] == kit.mysql.reader.port
        connect(kit.mysql, autocommit=True).cursor().execute(INSERT["sql"])
        connect(kit.mysql.reader).cursor().execute(SELECT["sql"])
        assert [c["instance"] for c in kit.mysql.calls if not c.get("housekeeping")] == [
            "mockkit-instance-1",
            "mockkit-instance-2",
        ]


# --- faults ----------------


def test_too_many_connections_twice_then_the_login_works():
    stub = {"connect": True, "error": {"code": 1040, "message": "Too many connections"}, "times": 2}
    with MysqlMock([stub]) as m:
        for client in (connect, connector):
            with pytest.raises(Exception, match="Too many connections") as e:
                client(m)
            assert e.value.args[0] == 1040
        connect(m).ping(reconnect=False)
        assert [c.get("error") for c in m.connections] == [1040, 1040, None] and m.unused() == []


@pytest.mark.parametrize("fault", ["connection_reset", "empty_response"])
def test_a_connection_closed_before_the_handshake(fault):
    with MysqlMock([{"connect": True, "fault": fault, "times": 1}]) as m:
        with pytest.raises(pymysql.err.OperationalError) as e:
            connect(m)
        assert e.value.args[0] in (2003, 2013)
        connect(m).ping(reconnect=False)


def test_a_slow_greeting_hits_the_connect_timeout_and_an_unused_connect_stub_is_reported():
    with MysqlMock([{"connect": True, "delay": 1.0, "times": 1}]) as m:
        assert m.unused() == ["inline#mysql[0]"]
        with pytest.raises(pymysql.err.OperationalError):
            connect(m, connect_timeout=0.2, read_timeout=0.2)
        connect(m).ping(reconnect=False)


def test_while_the_server_is_down_connections_are_refused():
    with MysqlMock(STUBS) as m:
        port, conn = m.port, connect(m)
        with m.down():
            with pytest.raises(pymysql.err.OperationalError):
                conn.ping(reconnect=False)
            with pytest.raises(pymysql.err.OperationalError) as e:
                pymysql.connect(host="127.0.0.1", port=port, user="app")
            assert e.value.args[0] == 2003 and "refused" in str(e.value)
        assert m.port == port
        connect(m).ping(reconnect=False)


@pytest.mark.parametrize("rows", [0, 2, 3])
def test_a_connection_lost_in_the_middle_of_a_result_set(rows):
    stub = {**SELECT, "fault": "empty_response", "after_rows": rows, "times": 1}
    with MysqlMock([stub, SELECT]) as m:
        cur = connect(m, cursorclass=pymysql.cursors.SSCursor).cursor()
        cur.execute(SELECT["sql"])
        got = []
        with pytest.raises(pymysql.err.OperationalError) as e:
            while (row := cur.fetchone()) is not None:
                got.append(row[0])
        assert got == [1, 2, 3][:rows] and e.value.args[0] == 2013
        cur._result.unbuffered_active = False  # PyMySQL reads the rest when it is collected; there is none
        assert m.unused() == []
        conn = connector(m)
        cur = conn.cursor()
        cur.execute(SELECT["sql"])
        assert cur.fetchall() == [(1,), (2,), (3,)]


def test_the_server_closes_a_connection_idle_longer_than_wait_timeout():
    kit = Kit()
    kit.load_doc({"mysql": [SELECT]})
    with kit:
        busy, idle, other = connect(kit.mysql), connect(kit.mysql), connector(kit.mysql)
        kit.clock.advance(hours=5)
        busy.ping(reconnect=False)
        idle_since = 5
        kit.clock.advance(hours=4)  # idle for 9 h: MySQL's wait_timeout is 28800 s
        busy.ping(reconnect=False)
        assert idle_since == 5
        with pytest.raises(pymysql.err.OperationalError) as e:
            idle.ping(reconnect=False)
        assert e.value.args[0] in (2006, 2013)
        with pytest.raises(mc.Error):
            other.cmd_query(SELECT["sql"])
        other.close()


@pytest.mark.parametrize(
    "stub,text",
    [
        ({"connect": True}, "needs one of"),
        ({"connect": True, "sql": "x", "delay": 1}, "one of them"),
        ({"connect": False, "delay": 1}, "`connect` is true"),
        ({"connect": True, "delay": 1, "rows": [[1]]}, "rows"),
        ({"sql": "x", "after_rows": 1, "columns": ["a"], "rows": [[1]]}, "`after_rows` needs `fault`"),
        ({"sql": "x", "after_rows": 2, "fault": "connection_reset", "columns": ["a"], "rows": [[1]]}, "0 to 1"),
    ],
)
def test_mistakes_in_fault_stubs_are_named(stub, text):
    with pytest.raises(MockError, match=text):
        MysqlMock([stub])


# --- IAM tokens ----------------


def iam_kit(**want) -> Kit:
    kit = Kit(tls=True)
    kit.mysql.configure(users={"app": rds.iam_user(**want)}, require_tls=True)
    kit.mysql_wanted = True
    return kit


def token(host, port, region="eu-west-1", user="app"):
    return boto3.client("rds", region_name=region).generate_db_auth_token(host, port, user)


def login(kit, password):
    connect(kit.mysql, password=password, ssl_ca=kit.ca_cert).close()


def test_a_token_is_refused_16_minutes_later():
    with iam_kit() as kit:
        made = token(kit.mysql.host, kit.mysql.port)
        login(kit, made)
        kit.clock.advance(minutes=14)
        login(kit, made)
        kit.clock.advance(minutes=2)
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            login(kit, made)
        assert "expired" in kit.mysql.connections[-1]["iam_problem"]
        assert "expired" in kit.causes()  # shown under a failed test


def test_putting_the_clock_at_a_date_does_not_expire_a_fresh_token():
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2030, 1, 1, tzinfo=timezone.utc)
    with iam_kit() as kit:
        kit.clock.set(t0)
        made = token(kit.mysql.host, kit.mysql.port)
        login(kit, made)
        kit.clock.set(t0 + timedelta(minutes=16))
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            login(kit, made)


def test_host_and_port_are_the_servers_own_unless_the_user_names_an_endpoint():
    with iam_kit() as kit:
        login(kit, token("localhost", kit.mysql.port))
        for bad in (token("elsewhere.example.com", kit.mysql.port), token(kit.mysql.host, 3306)):
            with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
                login(kit, bad)
    host = "db.abc.eu-west-1.rds.amazonaws.com"
    with iam_kit(host=host, port=3306) as kit:
        login(kit, token(host, 3306))


def test_the_region_a_token_was_signed_for_is_checked():
    host = "db.abc.eu-west-1.rds.amazonaws.com"
    with iam_kit(host=host, port=3306) as kit:  # the Region is read from the endpoint's name
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            login(kit, token(host, 3306, region="us-east-1"))
        assert "us-east-1" in kit.mysql.connections[-1]["iam_problem"]
    with iam_kit(region="eu-west-1") as kit:
        login(kit, token(kit.mysql.host, kit.mysql.port))
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            login(kit, token(kit.mysql.host, kit.mysql.port, region="us-east-1"))


# --- planted bug 1: missing commit ----------------


def save_pymysql(m, commit):
    conn = connect(m)
    conn.cursor().execute(INSERT["sql"])
    if commit:
        conn.commit()
    conn.close()


def save_connector(m, commit):
    conn = connector(m)
    conn.cursor().execute(INSERT["sql"])
    if commit:
        conn.commit()
    conn.close()


def save_aiomysql(m, commit):
    async def run():
        conn = await aiomysql.connect(host=m.host, port=m.port, user="app")
        async with conn.cursor() as cur:
            await cur.execute(INSERT["sql"])
        if commit:
            await conn.commit()
        conn.close()

    asyncio.run(run())


SAVES = [save_pymysql, save_connector, save_aiomysql]


def order_kit(**server) -> Kit:
    server = {"open_transactions": "fail", **server}
    kit = Kit(aws=False)
    kit.load_doc({"mysql": STUBS, "mysql_server": server})
    return kit


@pytest.mark.parametrize("save", SAVES)
def test_planted_a_missing_commit_fails_the_test(save):
    with order_kit() as kit:
        save(kit.mysql, commit=True)
        assert kit.mysql.committed == [INSERT["sql"]]
    with pytest.raises(MockError, match=r"missing commit(.|\n)*INSERT INTO orders \(id\) VALUES \(1\)"):
        with order_kit() as kit:
            save(kit.mysql, commit=False)


def test_a_missing_commit_on_an_open_connection_fails_too_and_the_switch_lets_it_through():
    with pytest.raises(MockError, match="missing commit"):
        with order_kit() as kit:
            conn = connect(kit.mysql)
            conn.cursor().execute(INSERT["sql"])
    assert conn.open
    with order_kit(open_transactions="ignore") as kit:
        save_pymysql(kit.mysql, commit=False)
    with pytest.raises(MockError, match="open_transactions"):
        order_kit(open_transactions="maybe")


def test_a_connection_given_back_to_a_connector_pool_without_commit_fails():
    with pytest.raises(MockError, match="missing commit"):
        with order_kit() as kit:
            pool = mc.pooling.MySQLConnectionPool(
                pool_name="p", pool_size=1, host=kit.mysql.host, port=kit.mysql.port, user="app", use_pure=True
            )
            conn = pool.get_connection()
            conn.cursor().execute(INSERT["sql"])
            conn.close()  # the pool resets the session: the server rolls back


def test_an_error_that_ends_the_transaction_is_no_missing_commit():
    dup = {"sql": "INSERT INTO log VALUES (1)", "error": {"code": 1062, "message": "Duplicate entry '1'"}}
    kit = Kit(aws=False)
    kit.load_doc({"mysql": [INSERT, dup], "mysql_server": {"open_transactions": "fail"}})
    with kit:
        with pytest.raises(pymysql.err.IntegrityError):
            with connect(kit.mysql) as conn, conn.cursor() as cur:  # closes without commit when it raises
                cur.execute(INSERT["sql"])
                cur.execute("INSERT INTO log VALUES (1)")
        deadline = time.monotonic() + 2
        while not kit.mysql.rolled_back and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (kit.mysql.committed, kit.mysql.rolled_back) == ([], [INSERT["sql"]])


@pytest.mark.parametrize("url", ["mysql+pymysql", "mysql+mysqlconnector"])
def test_sqlalchemy_rolls_back_by_itself_so_the_check_is_what_was_committed(url):
    with order_kit() as kit:
        engine = sa.create_engine(f"{url}://app@{kit.mysql.host}:{kit.mysql.port}/shop")
        with engine.connect() as conn:  # the bug: no conn.commit()
            conn.execute(sa.text(INSERT["sql"]))
        assert (kit.mysql.committed, kit.mysql.rolled_back) == ([], [INSERT["sql"]])
        with engine.begin() as conn:
            conn.execute(sa.text(INSERT["sql"]))
        assert kit.mysql.committed == [INSERT["sql"]]
        engine.dispose()


# --- planted bug 2: writing to the old writer after a failover ----------------


class Orders:
    """Keeps the writer it found first; `look_again` is the fix: ask both endpoints who the writer is now."""

    def __init__(self, endpoints, look_again):
        self.endpoints, self.look_again = endpoints, look_again
        self.writer = endpoints[0]

    def find_writer(self):
        for host, port in self.endpoints:
            with pymysql.connect(host=host, port=port, user="app") as conn, conn.cursor() as cur:
                cur.execute("SELECT @@innodb_read_only")
                if cur.fetchone()[0] == 0:
                    return host, port
        raise RuntimeError("no writer")

    def save(self):
        host, port = self.writer
        try:
            with pymysql.connect(host=host, port=port, user="app", autocommit=True) as conn:
                conn.cursor().execute(INSERT["sql"])
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1290 or not self.look_again:
                raise
            self.writer = self.find_writer()
            self.save()


def test_planted_writing_to_the_old_writer_after_a_failover():
    with order_kit(flavor="aurora") as kit:
        ends = [(kit.mysql.host, kit.mysql.port), (kit.mysql.reader.host, kit.mysql.reader.port)]
        good, bad = Orders(ends, look_again=True), Orders(ends, look_again=False)
        good.save(), bad.save()
        kit.mysql.failover()
        good.save()
        assert kit.mysql.calls[-1]["instance"] == "mockkit-instance-2"
        with pytest.raises(pymysql.err.OperationalError) as e:
            bad.save()
        assert e.value.args[0] == 1290


# --- planted bug 3: a token cached for 20 minutes ----------------


class Tokens:
    def __init__(self, kit, keep_minutes):
        self.kit, self.keep, self.made = kit, keep_minutes * 60, None

    def get(self):
        now = self.kit.clock.timestamp()
        if self.made is None or now - self.made[0] >= self.keep:
            self.made = (now, token(self.kit.mysql.host, self.kit.mysql.port))
        return self.made[1]


def test_planted_a_token_cached_for_20_minutes():
    with iam_kit() as kit:
        good, bad = Tokens(kit, keep_minutes=10), Tokens(kit, keep_minutes=20)
        for tokens in (good, bad):
            login(kit, tokens.get())
        kit.clock.advance(minutes=16)
        login(kit, good.get())
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            login(kit, bad.get())


# --- planted bug 4: a pool that does not recover from a reset on an idle connection ----------------


@pytest.mark.parametrize("url", ["mysql+pymysql", "mysql+mysqlconnector"])
@pytest.mark.parametrize("cut", ["dropped", "idle"])
def test_planted_a_pool_that_does_not_recover_from_a_closed_idle_connection(url, cut):
    def read(engine):
        with engine.connect() as conn:
            return len(conn.execute(sa.text(SELECT["sql"])).all())

    kit = Kit(aws=False)
    kit.load_doc({"mysql": [SELECT]})
    with kit:
        address = f"{url}://app@{kit.mysql.host}:{kit.mysql.port}/shop"
        good, bad = sa.create_engine(address, pool_pre_ping=True), sa.create_engine(address)
        assert read(good) == read(bad) == 3
        if cut == "dropped":
            kit.mysql.drop_connections()
        else:
            kit.clock.advance(hours=9)
        assert read(good) == 3
        with pytest.raises(sa.exc.DBAPIError):
            read(bad)
        good.dispose(), bad.dispose()


def test_an_aiomysql_pool_drops_a_closed_connection():
    async def run(m):
        async with aiomysql.create_pool(host=m.host, port=m.port, user="app", minsize=1, maxsize=1) as pool:
            for _ in range(2):
                async with pool.acquire() as conn, conn.cursor() as cur:
                    await cur.execute(SELECT["sql"])
                    assert len(await cur.fetchall()) == 3
                m.drop_connections()
                await asyncio.sleep(0.05)  # the loop reads the end of the stream

    with MysqlMock([SELECT]) as m:
        asyncio.run(run(m))
        assert len(m.connections) == 2


# --- the three ways to let time pass, and their mixes ----------------


@pytest.fixture
def freezers(monkeypatch):
    """time-machine and freezegun are not dependencies: a stand-in moves `time.time` and the clock botocore signs with.
    With the real libraries installed the tests use them."""
    import importlib.util
    import sys
    import types

    import botocore.auth

    class Frozen:
        def __init__(self, destination, tick=False):
            self.at, self.patch = destination, pytest.MonkeyPatch()

        def move_to(self, destination):
            self.at = destination

        def start(self):
            self.patch.setattr(time, "time", lambda: self.at.timestamp())
            self.patch.setattr(botocore.auth, "get_current_datetime", lambda *a, **k: self.at.replace(tzinfo=None))
            return self

        def stop(self):
            self.patch.undo()

    for name, call in (("time_machine", "travel"), ("freezegun", "freeze_time")):
        if importlib.util.find_spec(name) is None:
            module = types.ModuleType(name)
            setattr(module, call, Frozen)
            monkeypatch.setitem(sys.modules, name, module)


@pytest.mark.parametrize("minutes,fresh", [(14, True), (16, False)])
@pytest.mark.parametrize("way", ["advance", "time_machine", "freezegun"])
@pytest.mark.parametrize("dated", [False, True])
def test_a_token_ages_the_same_with_advance_alone_and_inside_frozen(freezers, way, minutes, fresh, dated):
    from contextlib import nullcontext
    from datetime import datetime, timezone

    with iam_kit() as kit:
        if dated:
            kit.clock.set(datetime(2030, 1, 1, tzinfo=timezone.utc))
        with nullcontext() if way == "advance" else kit.clock.frozen(using=way):
            old = token(kit.mysql.host, kit.mysql.port)
            login(kit, old)
            kit.clock.advance(minutes=minutes)
            if fresh:
                login(kit, old)
            else:
                with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
                    login(kit, old)
                assert "960 s old" in kit.mysql.connections[-1]["iam_problem"].replace("961", "960")
            login(kit, token(kit.mysql.host, kit.mysql.port))  # one made now is always fresh


@pytest.mark.parametrize("minutes,fresh", [(14, True), (16, False)])
@pytest.mark.parametrize("made_inside", [False, True])
def test_a_token_may_be_made_on_one_side_of_frozen_and_used_on_the_other(freezers, made_inside, minutes, fresh):
    with iam_kit() as kit:
        if made_inside:
            with kit.clock.frozen():
                old = token(kit.mysql.host, kit.mysql.port)
                kit.clock.advance(minutes=minutes)
            use = login
        else:
            old = token(kit.mysql.host, kit.mysql.port)

            def use(kit, password):
                with kit.clock.frozen():
                    kit.clock.advance(minutes=minutes)
                    login(kit, password)

        if fresh:
            use(kit, old)
        else:
            with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
                use(kit, old)
