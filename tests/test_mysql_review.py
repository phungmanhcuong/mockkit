"""What an independent review of the MySQL server and the Data API found (22 Dec 2026): correct code that failed, and
rules of a server that no test held. One test per finding."""

import json
import threading

import boto3
import pymysql
import pytest
from mysql import connector as mc

from mockkit import AwsMock, Kit, MockError, rds
from mockkit.mysql import MysqlMock

INSERT = {"sql_regex": "(?i)insert into orders", "affected_rows": 1, "lenient": True}
SQL = "INSERT INTO orders (id) VALUES (1)"


def connect(m, **kw):
    return pymysql.connect(host=m.host, port=m.port, user="app", **kw)


def run(m, *statements, **kw):
    """These statements on one connection, left open."""
    conn = connect(m, **kw)
    for sql in statements:
        conn.cursor().execute(sql)
    return conn


def code_of(cur, sql):
    with pytest.raises(pymysql.err.MySQLError) as e:
        cur.execute(sql)
    return e.value.args


def kit_with(*stubs, **server) -> Kit:
    kit = Kit(aws=False)
    kit.load_doc({"mysql": list(stubs), **({"mysql_server": server} if server else {})})
    return kit


# --- 1: a missing commit is noted, and fails only where the test asks for it ----------------


def give_up(m):
    """Correct code: the error leaves the `with`, the connection closes and the server rolls back."""
    with connect(m) as conn:
        conn.cursor().execute(SQL)
        raise ValueError("card declined")


def test_a_write_given_up_after_an_error_does_not_fail_the_test_by_default():
    with kit_with(INSERT) as kit:
        with pytest.raises(ValueError):
            give_up(kit.mysql)
    (note,) = kit.notes()
    assert "missing commit" in note and SQL in note
    assert "commit()" in note and "rollback()" in note and '"open_transactions"' in note  # both readings


@pytest.mark.parametrize("mode,notes", [("note", 1), ("ignore", 0)])
def test_note_and_ignore_never_fail(mode, notes):
    with kit_with(INSERT, open_transactions=mode) as kit:
        run(kit.mysql, SQL).close()
    assert len(kit.notes()) == notes


def test_fail_fails_and_names_both_readings():
    with pytest.raises(MockError, match=r"missing commit(.|\n)*commit\(\)(.|\n)*rollback\(\)") as e:
        with kit_with(INSERT, open_transactions="fail") as kit:
            run(kit.mysql, SQL).close()
    assert SQL in str(e.value) and kit.notes() == []


def test_a_test_that_failed_or_committed_has_no_note():
    with pytest.raises(ZeroDivisionError):
        with kit_with(INSERT) as kit:
            run(kit.mysql, SQL)
            raise ZeroDivisionError
    assert kit.notes() == []
    with kit_with(INSERT) as kit:
        run(kit.mysql, SQL).commit()
    assert kit.notes() == []


APP = """
import os, pymysql

def _conn():
    return pymysql.connect(host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]), user="app")

def save(ok):
    with _conn() as conn:
        conn.cursor().execute("INSERT INTO orders (id) VALUES (1)")
        if not ok:
            raise ValueError("card declined")
    return "saved"
"""


def project(pytester, mode):
    pytester.makepyfile(app_orders=APP)
    server = {"open_transactions": mode} if mode else {}
    mocks = {
        "env": {"DB_HOST": "{mysql_host}", "DB_PORT": "{mysql_port}"},
        "mysql_server": server,
        "mysql": [{"sql": SQL, "affected_rows": 1}],
    }
    (pytester.path / "orders.json").write_text(json.dumps(mocks))


def test_the_end_of_the_run_lists_the_note_with_the_test(pytester):
    project(pytester, None)
    pytester.makepyfile(
        test_orders="""
        import pytest, app_orders

        @pytest.mark.mockkit("orders.json")
        def test_save():
            assert app_orders.save(True) == "saved"
        """
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-W", "error")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*mockkit notes*", "*test_save*missing commit*", f"*{SQL}*"])


@pytest.mark.parametrize("mode", [None, "fail"])
def test_a_json_case_that_expects_an_error_is_exempt(pytester, mode):
    project(pytester, mode)
    raises = {"type": "ValueError", "match": "declined"}
    base = {"call": "app_orders:save"}
    cases = [
        {"name": "given up", "input": {"ok": False}, "raises": raises, "mocks": "orders.json"},
        {"name": "forgotten", "input": {"ok": True}, "output": "saved", "mocks": "orders.json"},
    ]
    (pytester.path / "orders.cases.json").write_text(json.dumps({**base, "cases": cases}))
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    text = result.stdout.str()
    if mode == "fail":
        result.assert_outcomes(passed=1, failed=1)
        assert "missing commit" in text
    else:
        result.assert_outcomes(passed=2)
        assert text.count("missing commit") == 1 and "forgotten" in text


# --- 2: a client that is told "0 rows" has nothing to commit ----------------


def test_a_write_without_affected_rows_needs_no_commit():
    with MysqlMock([{"sql": "DELETE FROM orders WHERE id = 1"}]) as m:
        cur = run(m, "DELETE FROM orders WHERE id = 1").cursor()
        assert cur.rowcount <= 0 and m.missing_commits() == []
        cur.connection.commit()
        assert m.committed == ["DELETE FROM orders WHERE id = 1"]


# --- 3: down means down, whatever the test reads meanwhile ----------------


def test_the_address_read_while_the_server_is_down_does_not_bring_it_up():
    with MysqlMock([]) as m:
        port = m.port
        with m.down():
            assert m.port == port and m.url.endswith(f":{port}")
            reader = m.reader.port  # asked for the first time
            for p in (port, reader):
                with pytest.raises(pymysql.err.OperationalError) as e:
                    pymysql.connect(host="127.0.0.1", port=p, user="app")
                assert e.value.args[0] == 2003
        assert (m.port, m.reader.port) == (port, reader)
        connect(m).close(), connect(m.reader).close()


# --- 5: variables ----------------


def test_common_variables_have_a_value_and_an_unknown_one_asks_for_a_stub():
    with MysqlMock([]) as m:
        cur = connect(m).cursor()
        for name, value in [("session.transaction_read_only", 0), ("PORT", 3306), ("require_secure_transport", 0),
                            ("max_user_connections", 0), ("sort_buffer_size", 262144),
                            ("tls_version", "TLSv1.2,TLSv1.3"),
                            ("innodb_buffer_pool_size", 134217728), ("datadir", "/var/lib/mysql/"),
                            ("gtid_executed", "")]:  # fmt: skip
            cur.execute(f"SELECT @@{name}")
            assert cur.fetchone() == (value,), name
        code, text = code_of(cur, "SELECT @@innodb_adaptive_max_sleep_delay")
        assert code == 1193 and "mockkit does not know" in text and "stub" in text


# --- 6: two threads that get the same id from one BeginTransaction stub ----------------


def test_an_id_given_out_twice_is_finished_after_two_commits():
    stubs = [
        rds.stub("rds-data", "BeginTransaction", rds.begin_transaction()),
        rds.stub("rds-data", "CommitTransaction", {"transactionStatus": "Transaction Committed"}),
    ]
    arns = {
        "resourceArn": "arn:aws:rds:us-east-1:123456789012:cluster:shop",
        "secretArn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:shop-AbCdEf",
    }
    both = threading.Barrier(2)
    failed = []

    def transaction():
        data = boto3.session.Session().client("rds-data", region_name="us-east-1")
        tx = data.begin_transaction(**arns)["transactionId"]
        both.wait(10)
        try:
            data.commit_transaction(transactionId=tx, **arns)
        except Exception as e:
            failed.append(e)

    with AwsMock(stubs):
        threads = [threading.Thread(target=transaction) for _ in range(2)]
        [t.start() for t in threads], [t.join(20) for t in threads]
        assert failed == []
        data = boto3.client("rds-data", region_name="us-east-1")
        with pytest.raises(data.exceptions.TransactionNotFoundException):
            data.commit_transaction(transactionId="mockkit-tx-1", **arns)


# --- 7: SQLSTATE ----------------


@pytest.mark.parametrize(
    "code,state",
    [(1264, "22003"), (1292, "22007"), (1052, "23000"), (1055, "42000"), (1305, "42000"), (1317, "70100"),
     (1227, "42000"), (1241, "21000"), (3140, "22032"), (1364, "HY000")],
)  # fmt: skip
def test_the_sqlstate_is_the_one_of_the_reference(code, state):
    with MysqlMock([{"sql": "x", "error": {"code": code, "message": "m"}}]) as m:
        conn = mc.connect(host=m.host, port=m.port, user="app", use_pure=True)
        with pytest.raises(mc.Error) as e:
            conn.cursor().execute("x")
        assert e.value.sqlstate == state


# --- 8: comments do not change what a statement does ----------------

NOTES = ["-- note\n{}", "# note\n{}", "/* a */ {}", "/* a */ -- b\n /* c */ {}", "{} -- after", "{} /* after */"]


@pytest.mark.parametrize("note", NOTES)
def test_a_commented_write_counts_and_a_reader_refuses_it(note):
    with MysqlMock([INSERT]) as m:
        conn = run(m, note.format(SQL))
        assert len(m.missing_commits()) == 1
        conn.commit()
        assert len(m.committed) == 1
    with MysqlMock([INSERT], role="reader") as m:
        assert code_of(connect(m).cursor(), note.format(SQL))[0] == 1290


@pytest.mark.parametrize("stubbed", [True, False])
@pytest.mark.parametrize("note", NOTES)
def test_a_commented_commit_commits(note, stubbed):
    with MysqlMock([INSERT, *([{"sql_regex": "COMMIT"}] if stubbed else [])]) as m:
        run(m, SQL, note.format("COMMIT"))
        assert m.committed == [SQL] and m.unmatched == []


def test_a_comment_sign_inside_a_value_is_no_comment():
    sql = "INSERT INTO orders (id, note) VALUES (1, 'a -- b # c /* d')"
    with MysqlMock([INSERT]) as m:
        run(m, sql, "/*!40101 SET autocommit = 1 */")  # the server runs what is in /*! ... */
        assert m.committed == [sql]


# --- 11: savepoints ----------------


def test_a_savepoint_that_is_gone_is_error_1305():
    with MysqlMock([INSERT]) as m:
        cur = run(m, "SAVEPOINT a", "SAVEPOINT b", "ROLLBACK TO SAVEPOINT a").cursor()
        assert code_of(cur, "ROLLBACK TO b") == (1305, "SAVEPOINT b does not exist")  # set after a
        cur.execute("RELEASE SAVEPOINT a")
        assert code_of(cur, "RELEASE SAVEPOINT a")[0] == 1305
        for sql in ("SAVEPOINT c", "COMMIT"):
            cur.execute(sql)
        assert code_of(cur, "ROLLBACK TO SAVEPOINT c")[0] == 1305
        cur.connection.autocommit(True)
        cur.execute("SAVEPOINT d")  # outside a transaction it is gone at once
        assert code_of(cur, "ROLLBACK TO d")[0] == 1305


# --- 12: session settings ----------------


def test_set_session_transaction_read_only_lasts_and_without_session_it_is_for_one_transaction():
    with MysqlMock([INSERT]) as m:
        conn = run(m, "SET SESSION TRANSACTION READ ONLY")
        cur = conn.cursor()
        for _ in range(2):
            assert code_of(cur, SQL)[0] == 1792
            conn.rollback()
        cur.execute("SELECT @@transaction_read_only, @@global.transaction_read_only")
        assert cur.fetchone() == (1, 0)
        cur.execute("START TRANSACTION READ WRITE")
        cur.execute(SQL)
        conn.commit()
        cur.execute("SET SESSION TRANSACTION READ WRITE")
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("BEGIN")
        assert code_of(cur, SQL)[0] == 1792
        conn.rollback()
        cur.execute(SQL)
        cur.execute("SET SESSION transaction_read_only = ON")
        conn.commit()
        assert code_of(cur, SQL)[0] == 1792


def test_a_session_variable_is_read_back_and_wait_timeout_closes():
    with MysqlMock([]) as m:
        conn = run(m, "SET SESSION wait_timeout = 60, time_zone = '+00:00', @@session.sql_notes = OFF",
                   "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")  # fmt: skip
        cur, other = conn.cursor(), connect(m)
        cur.execute("SELECT @@wait_timeout, @@time_zone, @@sql_notes, @@transaction_isolation, @@global.wait_timeout")
        assert cur.fetchone() == (60, "+00:00", 0, "READ-COMMITTED", 28800)
        cur.execute("SET wait_timeout = DEFAULT")
        cur.execute("SELECT @@wait_timeout")
        assert cur.fetchone() == (28800,)
        cur.execute("SET wait_timeout = 60")
        m.clock.advance(seconds=59)
        cur.execute("SELECT 1")
        m.clock.advance(seconds=61)
        assert code_of(cur, "SELECT 1")[0] in (2006, 2013)
        other.ping(reconnect=False)


# --- 13: XA ----------------


@pytest.mark.parametrize("autocommit", [True, False])
@pytest.mark.parametrize("end,outcome", [("COMMIT", "committed"), ("ROLLBACK", "rolled_back")])
def test_an_xa_transaction_ends_with_xa_commit_or_xa_rollback(autocommit, end, outcome):
    with MysqlMock([{"sql_regex": "^XA"}, INSERT]) as m:
        conn = run(m, "XA START 'x'", SQL, "XA END 'x'", "XA PREPARE 'x'", autocommit=autocommit)
        assert m.committed == m.rolled_back == []
        conn.cursor().execute(f"XA {end} 'x'")
        assert getattr(m, outcome) == [SQL] and m.missing_commits() == []


# --- 14: rules that worked, with no test to hold them ----------------


def test_a_connection_reset_turns_autocommit_on_again():
    with MysqlMock([]) as m:
        conn = run(m, "SET SESSION wait_timeout = 60")
        assert conn.get_autocommit() is False
        conn._execute_command(0x1F, b"")  # COM_RESET_CONNECTION
        conn._read_ok_packet()
        assert conn.get_autocommit() is True
        cur = conn.cursor()
        cur.execute("SELECT @@wait_timeout")
        assert cur.fetchone() == (28800,)


def test_unlock_tables_commits_only_after_lock_tables():
    with MysqlMock([INSERT, {"sql_regex": "LOCK TABLES"}]) as m:
        cur = run(m, SQL, "UNLOCK TABLES").cursor()
        assert m.committed == []
        for sql in ("LOCK TABLES orders WRITE", SQL):  # the first one commits what was open
            cur.execute(sql)
        assert len(m.committed) == 1
        cur.execute("UNLOCK TABLES")
        assert len(m.committed) == 2


def test_a_temporary_table_does_not_commit():
    with MysqlMock([INSERT, {"sql_regex": "TEMPORARY"}]) as m:
        run(m, SQL, "CREATE TEMPORARY TABLE t (a INT)", "DROP TEMPORARY TABLE t")
        assert m.committed == [] and len(m.missing_commits()) == 1


def test_after_an_error_only_a_new_write_asks_for_a_commit():
    dup = {"sql": "INSERT INTO log VALUES (1)", "error": {"code": 1062, "message": "Duplicate entry"}}
    with MysqlMock([INSERT, dup]) as m:
        conn = run(m, SQL)
        code_of(conn.cursor(), "INSERT INTO log VALUES (1)")
        assert m.missing_commits() == []  # still open: the error path may just close it
        conn.cursor().execute(SQL)
        assert len(m.missing_commits()) == 1


# --- 9: a secret stub is a plain dict ----------------


def test_a_secret_stub_can_be_written_to_a_json_file_and_an_error_put_into_a_stub_wins():
    sm = boto3.client("secretsmanager", region_name="us-east-1")
    secret = rds.secret("app", "pw", "db.example.com")
    plain = rds.secret_stub("prod/orders", secret)
    assert json.loads(json.dumps({"aws": [plain]})) == {"aws": [plain]}
    staged = rds.secret_stub("prod/orders", secret, pending=secret)
    for stub in (plain, staged):
        broken = {k: v for k, v in stub.items() if k != "response"}
        broken["error"] = rds.error("DecryptionFailure", "no key")
        with AwsMock([broken]):
            with pytest.raises(sm.exceptions.DecryptionFailure):
                sm.get_secret_value(SecretId="prod/orders")
