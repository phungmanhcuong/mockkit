"""Roadmap 5.3 (design L): binary columns, unsigned integers, the SQLSTATE of an error number, unknown variables."""

from decimal import Decimal

import pymysql
import pytest
from mysql import connector as mc

from mockkit import MockError
from mockkit.mysql import STATES, MysqlMock

PNG = bytes([0x89, 0x50, 0xFF, 0x00])


def connect(m):
    return pymysql.connect(host=m.host, port=m.port, user="app", autocommit=True)


@pytest.mark.parametrize("kind", ["BLOB", "BINARY", "VARBINARY"])
def test_binary_columns_are_bytes_in_text_and_prepared_rows(kind):
    stub = {
        "sql": "SELECT pic, name FROM files WHERE id = 1",
        "columns": [{"name": "pic", "type": kind}, "name"],
        "rows": [[PNG, "a"], ["iVD/AA==", "b"], [None, "c"]],  # a mock file holds bytes as base64 text
    }
    with MysqlMock([stub]) as m:
        cur = connect(m).cursor()
        cur.execute(stub["sql"])
        assert cur.fetchall() == ((PNG, "a"), (PNG, "b"), (None, "c"))
        conn = mc.connect(host=m.host, port=m.port, user="app", use_pure=True)
        for prepared in (False, True):
            cur = conn.cursor(prepared=prepared)
            cur.execute(stub["sql"])
            rows = cur.fetchall()
            assert bytes(rows[0][0]) == PNG and rows[0][1] == "a" and rows[2] == (None, "c")


def test_bytes_without_a_type_are_a_blob_and_bad_base64_is_named():
    with MysqlMock([{"sql": "SELECT b FROM t", "columns": ["b"], "rows": [[PNG]]}]) as m:
        cur = connect(m).cursor()
        cur.execute("SELECT b FROM t")
        assert cur.fetchone() == (PNG,)
    with pytest.raises(MockError, match="base64"):
        MysqlMock([{"sql": "x", "columns": [{"name": "b", "type": "BLOB"}], "rows": [["not base64!"]]}])


def test_unsigned_integers_hold_their_full_range():
    kinds = {"TINYINT": 2**8, "SMALLINT": 2**16, "INT": 2**32, "BIGINT": 2**64}
    stub = {
        "sql": "SELECT * FROM n",
        "columns": [{"name": k.lower(), "type": f"{k} UNSIGNED"} for k in kinds],
        "rows": [[v - 1 for v in kinds.values()]],
    }
    with MysqlMock([stub]) as m:
        cur = connect(m).cursor()
        cur.execute("SELECT * FROM n")
        assert cur.fetchone() == tuple(v - 1 for v in kinds.values())
        conn = mc.connect(host=m.host, port=m.port, user="app", use_pure=True)
        cur = conn.cursor(prepared=True)
        cur.execute("SELECT * FROM n")
        assert cur.fetchone() == tuple(v - 1 for v in kinds.values())


@pytest.mark.parametrize("kind,value", [("BIGINT", 2**63), ("INT UNSIGNED", -1), ("TINYINT", 200)])
def test_a_number_that_does_not_fit_its_column_is_named_at_load(kind, value):
    with pytest.raises(MockError, match=f"{value} does not fit {kind}"):
        MysqlMock([{"sql": "x", "columns": [{"name": "n", "type": kind}], "rows": [[value]]}])


def test_a_bound_binary_parameter_reaches_the_stub_as_bytes():
    with MysqlMock([{"sql_regex": "^INSERT", "affected_rows": 1}]) as m:
        conn = mc.connect(host=m.host, port=m.port, user="app", use_pure=True, autocommit=True)
        conn.cursor(prepared=True).execute("INSERT INTO files VALUES (%s)", (PNG,))
        assert m.calls[-1]["params"] == [PNG]


@pytest.mark.parametrize(
    "code,state,kind",
    [(1062, "23000", mc.IntegrityError), (1452, "23000", mc.IntegrityError), (1064, "42000", mc.ProgrammingError),
     (1146, "42S02", mc.ProgrammingError), (1213, "40001", mc.Error), (1205, "HY000", mc.DatabaseError)],
)  # fmt: skip
def test_an_error_without_a_state_gets_the_servers_sqlstate(code, state, kind):
    with MysqlMock([{"sql": "SELECT boom", "error": {"code": code, "message": "boom"}}]) as m:
        conn = mc.connect(host=m.host, port=m.port, user="app", use_pure=True)
        with pytest.raises(kind) as e:
            conn.cursor().execute("SELECT boom")
        assert (e.value.errno, e.value.sqlstate) == (code, state)


def test_a_state_in_the_stub_wins_and_every_state_has_five_characters():
    with MysqlMock([{"sql": "SELECT boom", "error": {"code": 1062, "state": "HY000", "message": "x"}}]) as m:
        with pytest.raises(mc.Error) as e:
            conn = mc.connect(host=m.host, port=m.port, user="app", use_pure=True)
            conn.cursor().execute("SELECT boom")
        assert e.value.sqlstate == "HY000"
    assert all(len(s) == 5 for s in STATES.values())


def test_an_unknown_variable_is_error_1193_and_a_stub_still_wins():
    stub = {"sql": "SELECT @@my_own", "columns": ["v"], "rows": [[5]]}
    with MysqlMock([stub]) as m:
        cur = connect(m).cursor()
        for sql in ("SELECT @@no_such_thing", "SELECT @@version, @@session.aurora_server_id"):  # Aurora only
            with pytest.raises(pymysql.err.OperationalError) as e:
                cur.execute(sql)
            assert e.value.args[0] == 1193 and "Unknown system variable" in e.value.args[1]
        cur.execute("SELECT @@my_own")
        assert cur.fetchone() == (5,)
        assert m.unmatched == []


def test_a_decimal_stays_a_decimal_next_to_the_new_types():
    stub = {"sql": "SELECT p FROM t", "columns": [{"name": "p", "type": "DECIMAL"}], "rows": [["1.10"]]}
    with MysqlMock([stub]) as m:
        cur = connect(m).cursor()
        cur.execute("SELECT p FROM t")
        assert cur.fetchone() == (Decimal("1.10"),)
