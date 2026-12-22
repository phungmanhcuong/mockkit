"""A MySQL server for tests: the real wire protocol on 127.0.0.1, answers from JSON stubs.

Any MySQL client connects to it unchanged (PyMySQL, mysql-connector, SQLAlchemy, aiomysql, JDBC, Go, ...). It speaks
protocol 10 with the text protocol (`COM_QUERY`) and the binary protocol (prepared statements), optional TLS,
and three authentication plugins. It does not run SQL: a stub names a statement and gives the result.

It keeps the state a driver can observe without SQL being run: the autocommit and in-transaction flags, which writes
were committed, a writer and a reader endpoint that `failover()` swaps, and connections the server closes.

Stub keys: `sql` (exact, whitespace and a final `;` ignored), `sql_regex` or `connect` (the login itself), `match`
(`params`, `database`, `user`), `columns`, `rows`, `affected_rows`, `last_insert_id`, `warnings`, `error`, `delay`,
`fault`, `after_rows`, plus `times`, `lenient`, `name`, `description`."""

from __future__ import annotations

import base64
import contextlib
import copy
import datetime as dt
import hashlib
import itertools
import json
import os
import re
import socket
import socketserver
import ssl
import struct
import threading
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

from .calllog import CallLog
from .clock import Clock
from .spec import MockError, available, check_operators, matches, unused
from .tlsutil import TlsMaterial

MYSQL_KEYS = {
    "sql",
    "sql_regex",
    "connect",
    "match",
    "columns",
    "rows",
    "affected_rows",
    "last_insert_id",
    "warnings",
    "error",
    "delay",
    "fault",
    "after_rows",
    "times",
    "lenient",
    "name",
    "description",
    "data_api",
}
CONNECT_KEYS = {"connect", "error", "fault", "delay", "times", "lenient", "name", "description"}
FAULTS = {"connection_reset", "empty_response"}
USER_KEYS = {"password", "plugin"}
SERVER_KEYS = {
    "version", "users", "require_tls", "default_plugin", "flavor", "instance_id", "role", "reader_instance_id",
    "open_transactions",
}  # fmt: skip
FLAVORS = ("mysql", "rds", "aurora")
PLUGINS = ("mysql_native_password", "caching_sha2_password", "mysql_clear_password")

# capability flags
LONG_PASSWORD, FOUND_ROWS, LONG_FLAG, CONNECT_WITH_DB, PROTOCOL_41 = 0x1, 0x2, 0x4, 0x8, 0x200
SSL_CAP, TRANSACTIONS, SECURE_CONNECTION, MULTI_RESULTS, PS_MULTI_RESULTS = 0x800, 0x2000, 0x8000, 0x20000, 0x40000
PLUGIN_AUTH, CONNECT_ATTRS, LENENC_AUTH = 0x80000, 0x100000, 0x200000
SERVER_STATUS_IN_TRANS, SERVER_STATUS_AUTOCOMMIT, SERVER_STATUS_IN_TRANS_READONLY = 0x0001, 0x0002, 0x2000
UNSIGNED_FLAG, BINARY_FLAG = 32, 128

TYPES = {  # name -> wire type code
    "TINYINT": 1, "SMALLINT": 2, "INT": 3, "FLOAT": 4, "DOUBLE": 5, "TIMESTAMP": 7, "BIGINT": 8, "DATE": 10,
    "TIME": 11, "DATETIME": 12, "JSON": 245, "DECIMAL": 246, "TEXT": 252, "VARCHAR": 253,
    "VARBINARY": 253, "BLOB": 252, "BINARY": 254,
}  # fmt: skip
BINARY_TYPES = {"BLOB", "BINARY", "VARBINARY"}  # bytes: the charset of the column is 63 (binary)
_BINARY_INT = {1: "<b", 2: "<h", 3: "<i", 8: "<q"}
# The SQLSTATE a server sends with an error number, from the MySQL error reference (the file names the page). Drivers
# choose their exception class from it. A number that is not there is HY000, the server's own general state.
STATES: dict[int, str] = {
    code: state
    for state, codes in json.loads((Path(__file__).parent / "data" / "mysql_states.json").read_text("utf-8"))[
        "states"
    ].items()
    for code in codes
}
_HOUSEKEEPING = re.compile(
    r"(set\b.*|begin( work)?|start transaction.*|(commit|rollback)( work)?( and( no)? chain)?|savepoint\b.*"
    r"|release savepoint\b.*|rollback( work)? to\b.*|use\s+\S+|do\b.*|flush\b.*)",
    re.I,
)
# Variables clients ask for, with the defaults of MySQL 8.0 where a client may read them
# (dev.mysql.com/doc/refman/8.0/en/server-system-variables.html, innodb-parameters.html). Another name is error 1193,
# as a name MySQL does not have is on a server; the message says that mockkit does not know it.
_VARIABLES = {
    "max_allowed_packet": 67108864, "auto_increment_increment": 1, "auto_increment_offset": 1,
    "character_set_client": "utf8mb4", "character_set_connection": "utf8mb4", "character_set_results": "utf8mb4",
    "character_set_server": "utf8mb4", "character_set_database": "utf8mb4", "character_set_system": "utf8mb3",
    "collation_connection": "utf8mb4_general_ci", "collation_server": "utf8mb4_0900_ai_ci",
    "collation_database": "utf8mb4_0900_ai_ci",
    "sql_mode": "STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION", "time_zone": "SYSTEM", "system_time_zone": "UTC",
    "transaction_isolation": "REPEATABLE-READ", "tx_isolation": "REPEATABLE-READ", "lower_case_table_names": 0,
    "wait_timeout": 28800, "interactive_timeout": 28800, "net_write_timeout": 60, "net_read_timeout": 30,
    "connect_timeout": 10, "license": "GPL", "init_connect": "", "query_cache_size": 0, "query_cache_type": "OFF",
    "innodb_lock_wait_timeout": 50, "lock_wait_timeout": 31536000, "innodb_rollback_on_timeout": 0,
    "max_connections": 151, "max_execution_time": 0, "max_prepared_stmt_count": 16382, "group_concat_max_len": 1024,
    "sql_select_limit": 18446744073709551615, "sql_safe_updates": 0, "sql_notes": 1, "sql_auto_is_null": 0,
    "sql_log_bin": 1, "foreign_key_checks": 1, "unique_checks": 1, "explicit_defaults_for_timestamp": 1,
    "default_storage_engine": "InnoDB", "storage_engine": "InnoDB", "performance_schema": 1, "log_bin": 1,
    "binlog_format": "ROW", "gtid_mode": "OFF", "server_id": 1, "server_uuid": "00000000-0000-0000-0000-000000000001",
    "hostname": "mockkit", "version_compile_os": "Linux", "version_compile_machine": "x86_64",
    "lc_time_names": "en_US", "lc_messages": "en_US", "local_infile": 0, "event_scheduler": "ON", "read_only": 0,
    "super_read_only": 0, "innodb_read_only": 0, "protocol_version": 10, "have_ssl": "YES", "have_openssl": "YES",
    "default_week_format": 0, "div_precision_increment": 4, "innodb_page_size": 16384, "innodb_version": "8.0.36",
    "optimizer_switch": "", "warning_count": 0, "error_count": 0, "last_insert_id": 0, "identity": 0, "insert_id": 0,
    "transaction_read_only": 0, "transaction_prealloc_size": 4096, "completion_type": "NO_CHAIN", "port": 3306,
    "socket": "/tmp/mysql.sock", "basedir": "/usr/", "datadir": "/var/lib/mysql/", "tmpdir": "/tmp",
    "character_sets_dir": "/usr/share/mysql-8.0/charsets/", "secure_file_priv": "NULL", "big_tables": 0,
    "bind_address": "*", "max_user_connections": 0, "max_connect_errors": 100, "max_error_count": 1024,
    "max_sort_length": 1024, "max_heap_table_size": 16777216, "max_join_size": 18446744073709551615,
    "max_sp_recursion_depth": 0, "tmp_table_size": 16777216, "net_buffer_length": 16384, "net_retry_count": 10,
    "sort_buffer_size": 262144, "join_buffer_size": 262144, "read_buffer_size": 131072, "read_rnd_buffer_size": 262144,
    "key_buffer_size": 8388608, "table_open_cache": 4000, "thread_cache_size": 9, "table_definition_cache": 2000,
    "open_files_limit": 5000, "back_log": 151, "long_query_time": 10, "slow_query_log": 0, "general_log": 0,
    "log_output": "FILE", "log_queries_not_using_indexes": 0, "log_timestamps": "UTC", "log_error_verbosity": 2,
    "low_priority_updates": 0, "old_alter_table": 0, "offline_mode": 0, "partial_revokes": 0, "sql_big_selects": 1,
    "sql_buffer_result": 0, "sql_log_off": 0, "sql_quote_show_create": 1, "sql_require_primary_key": 0,
    "sql_warnings": 0, "sql_generate_invisible_primary_key": 0, "skip_name_resolve": 0, "skip_networking": 0,
    "cte_max_recursion_depth": 1000, "eq_range_index_dive_limit": 200, "information_schema_stats_expiry": 86400,
    "optimizer_search_depth": 62, "default_tmp_storage_engine": "InnoDB", "default_table_encryption": 0,
    "default_authentication_plugin": "caching_sha2_password", "default_password_lifetime": 0,
    "default_collation_for_utf8mb4": "utf8mb4_0900_ai_ci", "require_secure_transport": 0,
    "tls_version": "TLSv1.2,TLSv1.3", "ssl_ca": "", "ssl_cert": "", "ssl_key": "", "ssl_cipher": "",
    "session_track_gtids": "OFF", "session_track_schema": 1, "session_track_state_change": 0,
    "session_track_transaction_info": "OFF", "gtid_executed": "", "gtid_purged": "", "gtid_next": "AUTOMATIC",
    "enforce_gtid_consistency": "OFF", "sync_binlog": 1, "binlog_row_image": "FULL", "log_replica_updates": 1,
    "pseudo_thread_id": 1, "version_compile_zlib": "1.2.13", "ft_min_word_len": 4, "updatable_views_with_limit": 1,
    "innodb_buffer_pool_size": 134217728, "innodb_flush_log_at_trx_commit": 1, "innodb_file_per_table": 1,
    "innodb_autoinc_lock_mode": 2, "innodb_strict_mode": 1, "innodb_deadlock_detect": 1, "innodb_ft_min_token_size": 3,
    "innodb_default_row_format": "dynamic", "innodb_flush_method": "fsync", "innodb_io_capacity": 200,
}  # fmt: skip
IDLE_TEXT = (  # dev.mysql.com/doc/relnotes/mysql/8.0/en/news-8-0-24.html (ER_CLIENT_INTERACTION_TIMEOUT)
    "The client was disconnected by the server because of inactivity. See wait_timeout and interactive_timeout for "
    "configuring this behavior."
)
IDLE_TIMEOUT = 28800  # seconds, the default of wait_timeout: a connection idle for longer (by the clock) is closed
OPEN_TRANSACTIONS = ("note", "fail", "ignore")

# Statements that end the open transaction before they run (dev.mysql.com/doc/refman/8.0/en/implicit-commit.html)
_DDL = re.compile(r"(alter|create|drop|truncate|rename|grant|revoke|(un)?install (plugin|component))\b", re.I)
_TEMPORARY = re.compile(r"(create|drop) temporary\b", re.I)
_IMPLICIT_COMMIT = re.compile(
    r"(begin\b|start transaction\b|lock tables?\b|set password\b|analyze\b|cache index\b|check table|flush\b"
    r"|load index\b|optimize\b|repair\b|reset (?!persist)|(start|stop|reset) (replica|slave)\b"
    r"|change (replication|master)\b)",
    re.I,
)
_DML = re.compile(r"(insert|update|delete|replace|load (data|xml))\b", re.I)
_AUTOCOMMIT = re.compile(
    r"(?:^set|,)\s*(?:session\s+|local\s+|@@(?:session\.|local\.)?)?autocommit\s*:?=\s*'?(0|1|on|off|true|false)\b",
    re.I,
)
_SAVEPOINT = re.compile(r"savepoint\s+`?([^`\s]+)`?", re.I)
_RELEASE = re.compile(r"release savepoint\s+`?([^`\s]+)`?", re.I)
_ROLLBACK_TO = re.compile(r"rollback(?: work)? to(?: savepoint)?\s+`?([^`\s]+)`?", re.I)


_COMMENT = re.compile(  # quoted text first, so a comment sign inside it is none; what `/*! ... */` holds is run
    r"""('[^'\\]*(?:\\.[^'\\]*)*'|"[^"\\]*(?:\\.[^"\\]*)*"|`[^`]*`)|/\*!\d*(.*?)\*/|/\*.*?\*/|--(?=\s|$)[^\n]*|\#[^\n]*""",
    re.S,
)
_ACCESS_MODE = re.compile(r"set\s+(session\s+|local\s+)?transaction\b.*\bread (only|write)\b", re.I)
_ISOLATION = re.compile(r"set\s+(?:session|local)\s+transaction\b.*\bisolation level ([a-z ]+?)\s*(?:,|$)", re.I)
_ASSIGNMENT = re.compile(
    r"(?:(?P<scope>session|local|global|persist|persist_only)\s+|@@(?:(?P<scope2>\w+)\.)?)?(?P<name>[a-z_]\w*)\s*:?=\s*"
    r"(?P<value>'[^']*'|\"[^\"]*\"|[+-]?\w+)$",
    re.I,
)


def norm(sql: str) -> str:
    """Whitespace collapsed, final `;` dropped: how a statement is compared."""
    return " ".join(sql.split()).rstrip(";").strip()


def bare(sql: str) -> str:
    """The statement as a server reads it: without its comments (they need the line ends), then as `norm`."""
    if "/*" in sql or "--" in sql or "#" in sql:
        sql = _COMMENT.sub(lambda m: m.group(1) or f" {m.group(2) or ''} ", sql)
    return norm(sql)


def core(text: str) -> str:
    """A bare statement from its verb on: for `WITH ... UPDATE` from the main statement."""
    if not re.match(r"with\b", text, re.I):
        return text
    text = re.sub(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"", "''", text)
    while (shorter := re.sub(r"\([^()]*\)", " ", text)) != text:
        text = shorter
    m = re.search(r"\b(select|insert|update|delete|replace)\b.*", text, re.I)
    return m.group() if m else text


def is_write(sql: str) -> bool:
    """A statement a read-only server refuses. `CALL` is not known: mockkit does not run the procedure."""
    text = core(sql)
    return _DML.match(text) is not None or (_DDL.match(text) is not None and _TEMPORARY.match(text) is None)


# --- wire format -------------------------------------------------------------------------------------------------


def lenenc_int(n: int) -> bytes:
    if n < 251:
        return bytes([n])
    if n < 1 << 16:
        return b"\xfc" + struct.pack("<H", n)
    if n < 1 << 24:
        return b"\xfd" + struct.pack("<I", n)[:3]
    return b"\xfe" + struct.pack("<Q", n)


def lenenc_str(b: bytes) -> bytes:
    return lenenc_int(len(b)) + b


def read_lenenc_int(buf: bytes, pos: int) -> tuple[int | None, int]:
    first = buf[pos]
    if first < 251:
        return first, pos + 1
    if first == 0xFB:
        return None, pos + 1
    size = {0xFC: 2, 0xFD: 3, 0xFE: 8}[first]
    return int.from_bytes(buf[pos + 1 : pos + 1 + size], "little"), pos + 1 + size


def read_lenenc_str(buf: bytes, pos: int) -> tuple[bytes | None, int]:
    n, pos = read_lenenc_int(buf, pos)
    return (None, pos) if n is None else (buf[pos : pos + n], pos + n)


def ok_packet(affected: int = 0, last_id: int = 0, warnings: int = 0, status: int = SERVER_STATUS_AUTOCOMMIT) -> bytes:
    return b"\x00" + lenenc_int(affected) + lenenc_int(last_id) + struct.pack("<HH", status, warnings)


def err_packet(code: int, message: str, state: str | None = None) -> bytes:
    state = state or STATES.get(code, "HY000")
    return b"\xff" + struct.pack("<H", code) + b"#" + state.encode()[:5].ljust(5, b"0") + message.encode()


def eof_packet(warnings: int = 0, status: int = SERVER_STATUS_AUTOCOMMIT) -> bytes:
    return b"\xfe" + struct.pack("<HH", warnings, status)


class Column(NamedTuple):
    name: str
    kind: str  # a key of TYPES, or an integer type and " UNSIGNED"
    code: int
    flags: int = 0


def column(name: str, kind: str) -> Column:
    base, unsigned = kind.removesuffix(" UNSIGNED"), kind.endswith(" UNSIGNED")
    if base not in TYPES or (unsigned and TYPES[base] not in _BINARY_INT):
        raise MockError(f"column type {kind!r} is unknown; use one of {sorted(TYPES)} (integers also with ' UNSIGNED')")
    flags = UNSIGNED_FLAG if unsigned else BINARY_FLAG if kind in BINARY_TYPES else 0
    return Column(name, kind, TYPES[base], flags)


def column_def(col: Column) -> bytes:
    code = col.code
    text = code in (252, 253, 254, 245) and col.kind not in BINARY_TYPES
    charset = 45 if text else 63  # utf8mb4 for text, binary for bytes, numbers and dates
    length = {1: 4, 2: 6, 3: 11, 4: 12, 5: 22, 8: 20, 10: 10, 12: 19, 7: 19, 11: 10}.get(code, 1020)
    name = lenenc_str(col.name.encode())
    return (
        lenenc_str(b"def") + lenenc_str(b"") + lenenc_str(b"") + lenenc_str(b"") + name + name + b"\x0c"
        + struct.pack("<HIBHB", charset, length, code, col.flags, 31 if code == 5 else 0) + b"\x00\x00"
    )  # fmt: skip


def infer(value: Any) -> str:
    if isinstance(value, bool):
        return "TINYINT"
    if isinstance(value, int):
        return "BIGINT UNSIGNED" if value >= 1 << 63 else "BIGINT"
    if isinstance(value, float):
        return "DOUBLE"
    if isinstance(value, (dict, list)):
        return "JSON"
    return "BLOB" if isinstance(value, bytes) else "VARCHAR"


def text_value(v: Any) -> bytes | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return b"1" if v else b"0"
    if isinstance(v, (dict, list)):
        return json.dumps(v).encode()
    if isinstance(v, bytes):
        return v
    return str(v).encode()


def _parse_dt(text: str) -> dt.datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise MockError(f"{text!r} is not a DATE or DATETIME value (YYYY-MM-DD[ HH:MM:SS[.ffffff]])")


def binary_value(v: Any, col: Column) -> bytes:
    """One value of a binary-protocol row (prepared statement), for a column of this type."""
    code = col.code
    if code in _BINARY_INT:
        fmt = _BINARY_INT[code]
        try:
            return struct.pack(fmt.upper() if col.flags & UNSIGNED_FLAG else fmt, int(v))
        except struct.error:
            raise MockError(f"{v} does not fit {col.kind} (column {col.name!r})") from None
    if code == 4:
        return struct.pack("<f", float(v))
    if code == 5:
        return struct.pack("<d", float(v))
    if code in (10, 12, 7):
        d = _parse_dt(str(v))
        date = struct.pack("<HBB", d.year, d.month, d.day)
        clock = bytes([d.hour, d.minute, d.second])
        if code == 10 or (d.hour, d.minute, d.second, d.microsecond) == (0, 0, 0, 0):
            return b"\x04" + date
        if d.microsecond:
            return b"\x0b" + date + clock + struct.pack("<I", d.microsecond)
        return b"\x07" + date + clock
    if code == 11:
        m = re.fullmatch(r"(-?)(\d+):(\d\d):(\d\d)(?:\.(\d{1,6}))?", str(v))
        if m is None:
            raise MockError(f"{v!r} is not a TIME value ([-]HH:MM:SS[.ffffff])")
        neg, hours, minutes, seconds, frac = m.groups()
        days, hours_left = divmod(int(hours), 24)
        base = bytes([1 if neg else 0]) + struct.pack("<IBBB", days, hours_left, int(minutes), int(seconds))
        if frac:
            return b"\x0c" + base + struct.pack("<I", int(frac.ljust(6, "0")))
        return b"\x08" + base
    return lenenc_str(text_value(v) or b"")


class Result:
    """What a stub answers, ready to write: columns and rows, or an OK, or an error."""

    def __init__(self, entry: dict):
        self.stub = entry
        self.error = entry.get("error")
        self.affected = int(entry.get("affected_rows", 0))
        self.last_id = int(entry.get("last_insert_id", 0))
        self.warnings = int(entry.get("warnings", 0))
        self.columns: list[Column] = []
        self.rows: list[list[Any]] = []
        rows, cols = entry.get("rows"), entry.get("columns")
        if rows is None and cols is None:
            return
        rows = rows or []
        if rows and isinstance(rows[0], dict):
            cols = cols or list(rows[0])
            rows = [[r.get(c["name"] if isinstance(c, dict) else c) for c in cols] for r in rows]
        if cols is None:
            raise MockError("`rows` without `columns` needs rows that are objects (column names are their keys)")
        for r in rows:
            if len(r) != len(cols):
                raise MockError(f"a row has {len(r)} values for {len(cols)} columns: {r!r}")
        for i, c in enumerate(cols):
            name, kind = (c["name"], c.get("type")) if isinstance(c, dict) else (c, None)
            if kind is None:
                kind = infer(next((r[i] for r in rows if r[i] is not None), None))
            self.columns.append(column(name, " ".join(kind.upper().split())))
        if any(c.kind in BINARY_TYPES for c in self.columns):
            rows = [[self._bytes(v, c) for v, c in zip(r, self.columns, strict=True)] for r in rows]
        self.rows = rows

    @staticmethod
    def _bytes(v: Any, col: Column) -> Any:
        """A binary column holds bytes; a mock file writes them as base64 text, as in an AWS stub."""
        if col.kind not in BINARY_TYPES or v is None or isinstance(v, bytes):
            return v
        try:
            return base64.b64decode(v, validate=True)
        except (ValueError, TypeError):
            raise MockError(f"{v!r} is not a {col.kind} value: give bytes, or base64 text in a mock file") from None

    def text_rows(self) -> list[bytes]:
        out = []
        for r in self.rows:
            parts = []
            for v in r:
                t = text_value(v)
                parts.append(b"\xfb" if t is None else lenenc_str(t))
            out.append(b"".join(parts))
        return out

    def binary_rows(self) -> list[bytes]:
        out = []
        n = len(self.columns)
        for r in self.rows:
            bitmap = bytearray((n + 9) // 8)
            body = b""
            for i, v in enumerate(r):
                if v is None:
                    bitmap[(i + 2) // 8] |= 1 << ((i + 2) % 8)
                else:
                    body += binary_value(v, self.columns[i])
            out.append(b"\x00" + bytes(bitmap) + body)
        return out


# --- the server --------------------------------------------------------------------------------------------------


class _Conn:
    """Packets over a socket (replaced by a TLS socket after the upgrade)."""

    def __init__(self, sock: socket.socket | ssl.SSLSocket):
        self.sock = sock
        self.seq = 0

    def _read(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("closed")
            data += chunk
        return data

    def read(self) -> bytes:
        payload = b""
        while True:
            head = self._read(4)
            size = int.from_bytes(head[:3], "little")
            self.seq = (head[3] + 1) % 256
            payload += self._read(size)
            if size < 0xFFFFFF:
                return payload

    def write(self, payload: bytes) -> None:
        out = b""
        while True:
            chunk, payload = payload[:0xFFFFFF], payload[0xFFFFFF:]
            out += len(chunk).to_bytes(3, "little") + bytes([self.seq]) + chunk
            self.seq = (self.seq + 1) % 256
            if len(chunk) < 0xFFFFFF:
                break
        self.sock.sendall(out)


def _scramble_native(password: str, nonce: bytes) -> bytes:
    if not password:
        return b""
    one = hashlib.sha1(password.encode()).digest()  # noqa: S324 - the protocol's own hash
    two = hashlib.sha1(nonce + hashlib.sha1(one).digest()).digest()  # noqa: S324
    return bytes(a ^ b for a, b in zip(one, two, strict=True))


def _scramble_sha2(password: str, nonce: bytes) -> bytes:
    if not password:
        return b""
    one = hashlib.sha256(password.encode()).digest()
    two = hashlib.sha256(hashlib.sha256(one).digest() + nonce).digest()
    return bytes(a ^ b for a, b in zip(one, two, strict=True))


def _count_params(sql: str) -> int:
    """`?` placeholders outside quotes and comments."""
    n, quote, i = 0, "", 0
    while i < len(sql):
        c = sql[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c == "-" and sql[i : i + 3] == "-- ":
            i = sql.find("\n", i) if "\n" in sql[i:] else len(sql)
        elif c == "?":
            n += 1
        i += 1
    return n


class _Transaction:
    """The transaction state of one session, as a driver sees it in the status flags, and what became of its writes.
    Rules: dev.mysql.com/doc/refman/8.0/en/commit.html, implicit-commit.html and innodb-error-handling.html."""

    def __init__(self) -> None:
        self.autocommit = True
        self.open = self.read_only = self.locked = False
        self.next_read_only: bool | None = None  # SET TRANSACTION without SESSION: for the next transaction only
        self.settings: dict[str, Any] = {}  # what SET SESSION changed
        self.failed = False  # the last write or statement in it got an error: the code's error path may just close
        self.writes: list[dict] = []  # the calls, in order; each gets its `outcome`
        self.savepoints: dict[str, int] = {}

    @property
    def status(self) -> int:
        return (
            (SERVER_STATUS_AUTOCOMMIT if self.autocommit else 0)
            | (SERVER_STATUS_IN_TRANS if self.open else 0)
            | (SERVER_STATUS_IN_TRANS_READONLY if self.open and self.read_only else 0)
        )

    @property
    def refuses_writes(self) -> bool:
        """The transaction that is open, or the one the next statement opens, is READ ONLY."""
        if self.open:
            return self.read_only
        if self.next_read_only is not None:
            return self.next_read_only
        return bool(self.settings.get("transaction_read_only"))

    @property
    def wait_timeout(self) -> int:
        value = self.settings.get("wait_timeout")
        return value if isinstance(value, int) else IDLE_TIMEOUT

    def begin(self, read_only: bool | None = None) -> None:
        self.read_only = self.refuses_writes if read_only is None else read_only
        self.open, self.next_read_only = True, None

    def uncommitted(self) -> list[str]:
        """The writes a missing commit loses: none when the client was told that no row changed, and none after an
        error, where closing without rollback() is the usual way out."""
        changed = not self.failed and any(w["affected_rows"] for w in self.writes)
        return [w["sql"] for w in self.writes] if changed else []

    def finish(self, outcome: str) -> None:
        for w in self.writes:
            w["outcome"] = outcome
        self.open = self.read_only = self.failed = False
        self.writes, self.savepoints = [], {}

    def follow(self, sql: str, call: dict, result: Result | None) -> None:
        """One bare statement and its answer (None: no stub)."""
        text, low = core(sql), sql.lower()
        if _IMPLICIT_COMMIT.match(text) or (_DDL.match(text) and not _TEMPORARY.match(text)):
            self.finish("committed")  # before the statement runs, so also when it fails
        if result is None or result.error is not None:
            self.failed = True
            if result is not None and result.error is not None and result.error["code"] == 1213:
                self.finish("rolled back")  # a deadlock rolls the whole transaction back; a lock timeout does not
            return
        if low.startswith("set"):
            self._set(sql)
        elif low.startswith(("begin", "start transaction")):
            self.begin(True if "read only" in low else False if "read write" in low else None)
        elif low.startswith(("xa start", "xa begin")):
            self.begin()
        elif low.startswith("lock table"):
            self.locked = True
        elif low.startswith("unlock table"):
            if self.locked:
                self.finish("committed")
            self.locked = False
        elif m := _ROLLBACK_TO.match(sql):
            name = m.group(1).lower()
            keep = self.savepoints.get(name, len(self.writes))
            for w in self.writes[keep:]:
                w["outcome"] = "rolled back"
            del self.writes[keep:]
            names = list(self.savepoints)  # in the order they were set: the later ones are gone
            for later in names[names.index(name) + 1 :] if name in names else ():
                del self.savepoints[later]
        elif low.startswith(("commit", "rollback", "xa commit", "xa rollback")):
            read_only = self.read_only
            self.finish("committed" if "commit" in low.split()[:2] else "rolled back")
            if low.endswith("and chain"):  # "and no chain" is the default
                self.begin(read_only)
        elif m := _RELEASE.match(sql):
            self.savepoints.pop(m.group(1).lower(), None)
        elif m := _SAVEPOINT.match(sql):
            if self.open or not self.autocommit:  # else it is a transaction of its own, and gone at once
                self.savepoints.pop(m.group(1).lower(), None)
                self.savepoints[m.group(1).lower()] = len(self.writes)
        elif _DML.match(text):
            self._opened_by_a_statement()
            call["affected_rows"], call["outcome"] = result.affected, "open" if self.open else "committed"
            if self.open:
                self.writes.append(call)
                self.failed = False
        elif re.match(r"\(*(select|table)\b", text, re.I) and re.search(r"\bfrom\b", low):
            self._opened_by_a_statement()

    def _opened_by_a_statement(self) -> None:
        """With autocommit off, the first statement that uses a table opens a transaction; with it on, the statement is
        a transaction of its own."""
        if not self.open and not self.autocommit:
            self.begin()
        self.next_read_only = None

    def _set(self, sql: str) -> None:
        """SET autocommit, SET [SESSION] TRANSACTION and SET [SESSION] name = value; an expression is not computed."""
        if m := _AUTOCOMMIT.search(sql):
            on = m.group(1).lower() in ("1", "on", "true")
            if on and not self.autocommit:
                self.finish("committed")
            self.autocommit = on
        if m := _ACCESS_MODE.match(sql):
            read_only = m.group(2).lower() == "only"
            if m.group(1):
                self.settings["transaction_read_only"] = int(read_only)
            else:
                self.next_read_only = read_only
        if m := _ISOLATION.match(sql):
            self.settings["transaction_isolation"] = "-".join(m.group(1).upper().split())
        for part in re.split(r""",(?=(?:[^'"]|'[^']*'|"[^"]*")*$)""", sql[3:]) if len(sql) < 4096 else ():
            m = _ASSIGNMENT.match(part.strip())
            if m is None or (m["scope"] or m["scope2"] or "session").lower() not in ("session", "local"):
                continue
            name, value = m["name"].lower(), m["value"]
            switch = {"on": 1, "true": 1, "off": 0, "false": 0}.get(value.lower())
            if value.lower() == "default":
                self.settings.pop(name, None)
            elif switch is not None and isinstance(_VARIABLES.get(name), int):
                self.settings[name] = switch
            else:
                self.settings[name] = int(value) if re.fullmatch(r"[+-]?\d+", value) else value.strip("'\"")

    def reset(self) -> None:
        """A connection reset: the session is as new."""
        self.autocommit, self.locked, self.next_read_only, self.settings = True, False, None, {}


class _Endpoint:
    """One database instance: a TCP port, with the role and the name of the instance behind it."""

    def __init__(self, mock: MysqlMock, instance_id: str, role: str):
        self.mock, self.instance_id, self.role = mock, instance_id, role
        self.sessions: set[_Session] = set()
        self.server: socketserver.ThreadingTCPServer | None = None
        self.held = 0  # the port to listen on again after `down()`

    @property
    def host(self) -> str:
        self.mock.host_read = True
        return "127.0.0.1"

    @property
    def port(self) -> int:
        self.mock.host_read = True
        if self.server is None and self.held:  # down: the address is known, and nothing listens
            return self.held
        if self.server is None:
            self.listen()
        assert self.server is not None
        port = int(self.server.server_address[1])
        if self.mock.is_down:  # asked for the first time while down
            self.hold()
        return port

    def hold(self) -> None:
        """Stop listening and remember the port."""
        if self.server is not None:
            self.held = int(self.server.server_address[1])
            self.close()

    def release(self) -> None:
        port, self.held = self.held, 0
        if port:
            self.listen(port)

    @property
    def url(self) -> str:
        return f"mysql://{self.host}:{self.port}"

    def listen(self, port: int = 0) -> None:
        if self.server is not None:
            return
        mock, endpoint = self.mock, self
        mock.prepare_tls()

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                session = _Session(mock, endpoint, self.request)
                with mock._lock:
                    endpoint.sessions.add(session)
                try:
                    session.run()
                except (ConnectionError, OSError, ssl.SSLError):
                    pass  # a client that hangs up or fails the handshake
                except Exception as exc:  # a bug in mockkit or a bad stub: shown at the end of the test
                    with mock._lock:
                        mock.errors.append(exc)
                finally:
                    session.end()
                    with mock._lock:
                        endpoint.sessions.discard(session)
                    session.conn.sock.close()  # the TLS socket is a new object: socketserver closes only the first
                    session.done.set()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

            def handle_error(self, request: Any, client_address: Any) -> None:  # reported through `errors`
                pass

        self.server = Server(("127.0.0.1", port), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


class MysqlMock:
    """A MySQL server on 127.0.0.1. `host` / `port` once started. Use it as a context manager or through a Kit.
    `reader` is a second endpoint of the same database (an Aurora replica): the same stubs, the other role."""

    def __init__(
        self,
        entries: list[dict] | None = None,
        *,
        tls: bool | TlsMaterial = False,
        require_tls: bool = False,
        users: dict[str, dict] | None = None,
        version: str | None = None,
        default_plugin: str = "mysql_native_password",
        flavor: str = "mysql",
        instance_id: str = "mockkit-instance-1",
        role: str = "writer",
        reader_instance_id: str = "mockkit-instance-2",
        open_transactions: str = "note",
        clock: Clock | None = None,
    ):
        self.entries: list[dict] = []
        self.calls: list[dict] = []  # every statement a client sent (housekeeping ones have housekeeping=True)
        self.unmatched: list[dict] = []
        self.why: dict[int, list[str]] = {}
        self.log: CallLog | None = None
        self.tls = bool(tls) or require_tls
        self._material = tls if isinstance(tls, TlsMaterial) else None
        self._owns_material = False
        self._first = _Endpoint(self, instance_id, role)
        self.reader = _Endpoint(self, reader_instance_id, "reader")  # listens when its port is asked for
        self.configure(
            users=users,
            **({"version": version} if version else {}),
            require_tls=require_tls,
            default_plugin=default_plugin,
            flavor=flavor,
            instance_id=instance_id,
            role=role,
            reader_instance_id=reader_instance_id,
            open_transactions=open_transactions,
        )
        self.connections: list[dict] = []  # who connected: user, database, tls, plugin
        self.errors: list[Any] = []
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._lost: list[tuple[str, list[str]]] = []  # (connection, writes) that ended without COMMIT
        self.host_read = False
        self.is_down = False  # inside `down()`
        self.clock = clock or Clock()  # the Kit's own: token age and wait_timeout read it
        self.clock.listeners.append(self._close_idle)
        self.add(entries or [])

    def configure(self, **cfg: Any) -> None:
        """Server settings (the keys of `mysql_server`); keys not given stay as they are."""
        check_server(cfg, "configure")
        self.users: dict[str, dict] = cfg.get("users", getattr(self, "users", {}))
        self.version: str = cfg.get("version", getattr(self, "version", "8.0.36-mockkit"))
        self.require_tls: bool = bool(cfg.get("require_tls", getattr(self, "require_tls", False)))
        self.default_plugin: str = cfg.get("default_plugin", getattr(self, "default_plugin", PLUGINS[0]))
        self.flavor: str = cfg.get("flavor", getattr(self, "flavor", "mysql"))
        self.open_transactions: str = cfg.get("open_transactions", getattr(self, "open_transactions", "note"))
        self._first.instance_id = cfg.get("instance_id", self._first.instance_id)
        self.reader.instance_id = cfg.get("reader_instance_id", self.reader.instance_id)
        if "role" in cfg:
            self._first.role, self.reader.role = cfg["role"], {"writer": "reader", "reader": "writer"}[cfg["role"]]
        if "version" not in cfg and self.flavor == "aurora" and "mysql_aurora" not in self.version:
            self.version = "8.0.mysql_aurora.3.05.2"
        if self.require_tls:
            self.tls = True

    # stubs ---------------------------------------------------------------------------------------------------------
    def add(self, entries: list[dict]) -> None:
        n = len(self.entries)
        for i, e in enumerate(entries):
            e = copy.deepcopy(e)  # a stub list can be reused
            e.pop("_used", None)
            prepare_stub(e, e.get("_src") or f"inline#mysql[{n + i}]")
            e["_used"] = 0
            with self._lock:
                self.entries.append(e)

    def unused(self) -> list[str]:
        with self._lock:
            return unused(self.entries)

    # lifecycle -----------------------------------------------------------------------------------------------------
    @property
    def host(self) -> str:
        return self._first.host

    @property
    def port(self) -> int:
        return self._first.port

    @property
    def url(self) -> str:
        return self._first.url

    @property
    def role(self) -> str:
        """The role behind `port` now: "writer" or "reader"."""
        return self._first.role

    @property
    def instance_id(self) -> str:
        return self._first.instance_id

    def places(self) -> dict[str, Callable[[], str | int]]:
        """The placeholders of `env` and of AWS answers, each with a function that gives its value."""
        first, reader = self._first, self.reader
        return {
            "{mysql_host}": lambda: first.host, "{mysql_port}": lambda: first.port, "{mysql_url}": lambda: first.url,
            "{mysql_reader_host}": lambda: reader.host, "{mysql_reader_port}": lambda: reader.port,
            "{mysql_reader_url}": lambda: reader.url,
        }  # fmt: skip

    @property
    def ca_cert(self) -> str:
        if not self.tls:
            raise MockError("ca_cert: this MySQL server has no TLS; start it with tls=True")
        if self._material is None:
            self.start()
        assert self._material is not None and self._material.ca_file is not None
        return self._material.ca_file

    def prepare_tls(self) -> None:
        if self.tls and self._material is None:
            self._material, self._owns_material = TlsMaterial(), True

    def start(self) -> MysqlMock:
        self._first.listen()
        return self

    def stop(self) -> None:
        self._first.close()
        self.reader.close()
        if self._owns_material and self._material is not None:
            self._material.close()
            self._material, self._owns_material = None, False

    # what happens to a database ------------------------------------------------------------------------------------
    def _sessions(self) -> list[_Session]:
        with self._lock:
            return [*self._first.sessions, *self.reader.sessions]

    def drop_connections(self) -> None:
        """Close every live connection from the server's side, as a restart or a network device does. An open
        transaction is rolled back. The next statement on such a connection fails (2006 or 2013)."""
        for s in self._sessions():
            s.close_from_server()

    def failover(self) -> None:
        """The reader becomes the writer and the writer a reader; live connections to both are closed, because Aurora
        restarts both instances (Concepts.AuroraHighAvailability.html in the Aurora User Guide).
        Each port stays with its instance: code that goes on writing to the old writer gets error 1290."""
        self._first.role, self.reader.role = self.reader.role, self._first.role
        self.drop_connections()

    @contextlib.contextmanager
    def down(self) -> Iterator[None]:
        """`with m.down():` nothing listens: live connections are closed and a new one is refused (error 2003). The
        same ports listen again at the end."""
        ends = (self._first, self.reader)
        self._first.listen()
        self.is_down = True
        for e in ends:
            e.hold()
        self.drop_connections()
        try:
            yield
        finally:
            self.is_down = False
            for e in ends:
                e.release()

    def _close_idle(self) -> None:
        """The clock moved: a connection without a statement for longer than `wait_timeout` is closed."""
        for s in self._sessions():
            if s.idle_for() > s.tx.wait_timeout:
                s.close_from_server(idle=True)

    # transactions --------------------------------------------------------------------------------------------------
    def _writes(self, *outcomes: str) -> list[str]:
        with self._lock:
            return [c["sql"] for c in self.calls if c.get("outcome") in outcomes]

    @property
    def committed(self) -> list[str]:
        """The INSERT, UPDATE, DELETE, REPLACE and LOAD DATA statements that were committed, in order."""
        return self._writes("committed")

    @property
    def rolled_back(self) -> list[str]:
        """Those that were rolled back: by ROLLBACK, a deadlock, or a connection that ended without COMMIT."""
        return self._writes("rolled back", "lost")

    def missing_commits(self) -> list[str]:
        """One text per transaction with writes that nothing committed or rolled back: its connection was closed, or
        is still open. What becomes of them is `open_transactions`: "note" (listed at the end of the run), "fail" (the
        test fails) or "ignore"."""
        with self._lock:
            found = [(who, "ended", sql) for who, sql in self._lost]
            for s in [*self._first.sessions, *self.reader.sessions]:
                if sql := s.tx.uncommitted():
                    found.append((s.who, "is still open", sql))
        return [
            f"missing commit: {who} {how} inside a transaction with writes, so a server keeps none of them:\n"
            + "\n".join(f"  {q}" for q in sql)
            + "\n  a forgotten commit: call commit(), or turn autocommit on"
            "\n  given up after an error: call rollback(), so that the code says it"
            '\n  (note, fail or ignore: "mysql_server": {"open_transactions": "ignore"})'
            for who, how, sql in found
        ]

    def __enter__(self) -> MysqlMock:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def raise_handler_errors(self) -> None:
        if self.errors:
            raise MockError(f"MySQL stub handler failed: {self.errors[0]!r}")

    # answering -----------------------------------------------------------------------------------------------------
    def answer(self, sql: str, ctx: dict) -> Result | None:
        """The stub's result (or housekeeping's); None when nothing answers, which is recorded as unmatched."""
        text = norm(sql)
        plain = bare(sql)  # what the statement does; a stub is matched with its comments
        req = {
            "sql": text,
            "params": ctx.get("params"),
            "prepared": ctx["prepared"],
            "user": ctx["user"],
            "database": ctx["database"],
            "instance": ctx["endpoint"].instance_id,
        }
        ctx["call"] = req
        with self._lock:
            hit = next((e for e in self.entries if available(e) and self._fits(e, text, req)), None)
            refusal = None if hit is not None and "error" in hit else refused(plain, ctx)
            if refusal is not None:  # the server says no whatever the stub would answer; the stub is not used up
                self.calls.append({**req, "refused": refusal["code"]})
                if self.log is not None:
                    self.log.answered(self.log.add("mysql", text, req), None)
                return Result({"error": refusal})
            if hit is None and (result := housekeeping(plain, ctx)) is not None:
                req["housekeeping"] = True
                self.calls.append(req)
                return result
            self.calls.append(req)
            logged = self.log.add("mysql", text, req) if self.log is not None else None
            if hit is not None:
                hit["_used"] += 1
            else:
                self.why[id(req)] = [
                    f"  {e.get('name', e['_src'])}: {self._why_not(e, text, req)}" for e in self.entries
                ]
                self.unmatched.append(req)
            if logged is not None and self.log is not None:
                self.log.answered(logged, (hit.get("name", hit["_src"]) if hit else None))
        return Result(hit) if hit is not None else None

    def login_stub(self) -> dict | None:
        """The `connect` stub for a new connection, counted as used."""
        with self._lock:
            hit = next((e for e in self.entries if "connect" in e and available(e)), None)
            if hit is not None:
                hit["_used"] += 1
        return hit

    def lookup(self, sql: str) -> Result | None:
        """The columns a prepared statement will answer with (found by its text, nothing is counted)."""
        text = norm(sql)
        with self._lock:
            for e in self.entries:
                if available(e) and self._fits(e, text, None):
                    return Result(e)
        return None

    @staticmethod
    def _fits(e: dict, text: str, req: dict | None) -> bool:
        if "connect" in e:
            return False
        if "sql" in e and norm(e["sql"]) != text:
            return False
        if "sql_regex" in e and re.search(e["sql_regex"], text) is None:
            return False
        if req is None:
            return True
        m = e.get("match", {})
        return (
            ("params" not in m or isinstance(m["params"], dict) or _fits_params(m["params"], req["params"]))
            and ("database" not in m or m["database"] == req["database"])
            and ("user" not in m or m["user"] == req["user"])
        )

    def _why_not(self, e: dict, text: str, req: dict) -> str:
        if not available(e):
            return f"used up (times={e['times']})"
        if "connect" in e:
            return "answers a login, not a statement"
        if "sql" in e and norm(e["sql"]) != text:
            return f"sql: stub has {norm(e['sql'])!r}"
        if "sql_regex" in e and re.search(e["sql_regex"], text) is None:
            return f"sql_regex {e['sql_regex']!r} does not match"
        m = e.get("match", {})
        for key in ("params", "database", "user"):
            if key == "params" and isinstance(m.get(key), dict):
                continue  # named parameters belong to the Data API
            if key in m and not (_fits_params(m[key], req[key]) if key == "params" else m[key] == req[key]):
                return f"match.{key}: stub wants {m[key]!r}, the call has {req[key]!r}"
        return "differs"


def check_server(cfg: Any, src: str) -> None:
    """The `mysql_server` settings of a mock file (or the keyword arguments of `MysqlMock`)."""
    if not isinstance(cfg, dict):
        raise MockError(f"{src}: `mysql_server` must be an object")
    bad = set(cfg) - SERVER_KEYS
    if bad:
        raise MockError(f"{src}: unknown mysql_server key(s) {sorted(bad)}; allowed {sorted(SERVER_KEYS)}")
    users = cfg.get("users") or {}
    if not isinstance(users, dict):
        raise MockError(f"{src}: mysql_server.users maps a user name to {{password, plugin}}")
    for name, u in users.items():
        bad = set(u) - USER_KEYS
        if bad:
            raise MockError(f"{src}: mysql user {name!r}: unknown key(s) {sorted(bad)}; allowed {sorted(USER_KEYS)}")
        if u.get("plugin", PLUGINS[0]) not in PLUGINS:
            raise MockError(f"{src}: mysql user {name!r}: plugin must be one of {list(PLUGINS)}")
    if cfg.get("default_plugin", PLUGINS[0]) not in PLUGINS[:2]:
        raise MockError(f"{src}: default_plugin must be one of {list(PLUGINS[:2])}")
    if cfg.get("flavor", "mysql") not in FLAVORS:
        raise MockError(f"{src}: flavor must be one of {list(FLAVORS)}")
    if cfg.get("role", "writer") not in ("writer", "reader"):
        raise MockError(f"{src}: role must be writer or reader")
    if cfg.get("open_transactions", "note") not in OPEN_TRANSACTIONS:
        raise MockError(f"{src}: open_transactions must be one of {list(OPEN_TRANSACTIONS)}")


def _fits_params(want: Any, got: list | None) -> bool:
    return got is not None and matches(want, got)


def prepare_stub(e: dict, src: str) -> dict:
    """Check a MySQL stub (keys, shapes, that its rows can be encoded) once, when it is added."""
    if "_src" in e:
        return e
    bad = set(e) - MYSQL_KEYS
    if bad:
        raise MockError(f"{src}: unknown key(s) {sorted(bad)}; allowed {sorted(MYSQL_KEYS)}")
    if sum(k in e for k in ("sql", "sql_regex", "connect")) != 1:
        raise MockError(f"{src}: give `sql` (the statement), `sql_regex` or `connect` (the login), one of them")
    if "connect" in e:
        if e["connect"] is not True:
            raise MockError(f"{src}: `connect` is true: the stub answers a login; got {e['connect']!r}")
        if set(e) - CONNECT_KEYS:
            raise MockError(
                f"{src}: a `connect` stub takes {sorted(CONNECT_KEYS)}; remove {sorted(set(e) - CONNECT_KEYS)}"
            )
        if not {"error", "fault", "delay"} & set(e):
            raise MockError(f"{src}: a `connect` stub needs one of `error`, `fault`, `delay`")
    for k in ("sql", "sql_regex"):
        if k in e and not isinstance(e[k], str):
            raise MockError(f"{src}: `{k}` must be text, got {e[k]!r}")
    if "sql_regex" in e:
        try:
            re.compile(e["sql_regex"])
        except re.error as err:
            raise MockError(f"{src}: `sql_regex` is not a valid regular expression ({err})") from None
    if "fault" in e and e["fault"] not in FAULTS:
        raise MockError(f"{src}: unknown fault {e['fault']!r}; use one of {sorted(FAULTS)}")
    if "after_rows" in e:
        after, rows = e["after_rows"], len(e.get("rows") or [])
        if "fault" not in e or "rows" not in e:
            raise MockError(f"{src}: `after_rows` needs `fault` and `rows`: the fault comes after that many rows")
        if isinstance(after, bool) or not isinstance(after, int) or not 0 <= after <= rows:
            raise MockError(f"{src}: `after_rows` must be 0 to {rows} (the stub's rows), got {after!r}")
    shown = [k for k in ("rows", "error", "affected_rows") if k in e]
    if "error" in e and len(shown) > 1:
        raise MockError(f"{src}: `error` answers alone; remove {shown[1]!r}")
    given = e.get("error")
    if given is not None and not (isinstance(given, dict) and isinstance(given.get("code"), int)):
        raise MockError(f'{src}: `error` is {{"code": 1062, "state": "23000", "message": "..."}}')
    if "data_api" in e and not isinstance(e["data_api"], bool):
        raise MockError(f"{src}: `data_api` must be true or false, got {e['data_api']!r}")
    times = e.get("times")
    if times is not None and (isinstance(times, bool) or not isinstance(times, int) or times < 1):
        raise MockError(f"{src}: `times` must be a positive integer, got {times!r}")
    if "lenient" in e and not isinstance(e["lenient"], bool):
        raise MockError(f"{src}: `lenient` must be true or false, got {e['lenient']!r}")
    check_operators(e.get("match"), src)
    try:
        r = Result(e)
        r.text_rows(), r.binary_rows()
    except (MockError, ValueError, TypeError) as err2:
        raise MockError(f"{src}: {err2}") from None
    e["_src"], e["_used"] = src, 0
    return e


def refused(text: str, ctx: dict) -> dict | None:
    """The error for a write where nothing can be written: on a reader, or in a READ ONLY transaction."""
    if not is_write(text):
        return None
    if ctx["endpoint"].role == "reader":
        # docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/rds-proxy-endpoints.html shows this answer of a reader
        return {
            "code": 1290,
            "message": "The MySQL server is running with the --read-only option so it cannot execute this statement",
        }
    if ctx["tx"].refuses_writes:
        return {"code": 1792, "message": "Cannot execute statement in a READ ONLY transaction."}
    return None


def _variable(var: str, ctx: dict, everywhere: bool = False) -> Any:
    """A server variable `SELECT @@var` asks for; Aurora and RDS have a few of their own. `everywhere`
    is `@@global.var`, which SET SESSION does not change. KeyError: mockkit does not know it."""
    endpoint, aurora = ctx["endpoint"], ctx["flavor"] == "aurora"
    if var == "version":
        return ctx["version"]
    if var == "version_comment":
        return "MySQL Community Server (GPL)" if aurora else "Source distribution"
    if var == "autocommit":
        return int(ctx["tx"].autocommit)
    if aurora and var == "aurora_server_id":
        return endpoint.instance_id
    if aurora and var == "aurora_version":
        return "3.05.2"
    if not everywhere and var in ctx["tx"].settings:
        return ctx["tx"].settings[var]
    if endpoint.role == "reader" and var == ("innodb_read_only" if aurora else "read_only"):
        return 1
    return _VARIABLES[var]


def housekeeping(text: str, ctx: dict) -> Result | None:
    """What every client sends around its work (SET, BEGIN, COMMIT, `SELECT @@var`, ...): answered without a stub."""
    low = text.lower()
    if m := re.fullmatch(r"use\s+`?([^`\s]+)`?", text, re.I):
        ctx["database"] = m.group(1)
        return Result({})
    if _HOUSEKEEPING.fullmatch(text):
        m = _ROLLBACK_TO.match(text) or _RELEASE.match(text)
        if m and m.group(1).lower() not in ctx["tx"].savepoints:  # dev.mysql.com/doc/refman/8.0/en/savepoint.html
            return Result({"error": {"code": 1305, "message": f"SAVEPOINT {m.group(1)} does not exist"}})
        return Result({})
    if low == "select 1":
        return Result({"columns": ["1"], "rows": [[1]]})
    if low in ("select database()", "select schema()"):
        return Result({"columns": [{"name": "DATABASE()", "type": "VARCHAR"}], "rows": [[ctx["database"]]]})
    if low in ("select version()", "select @@version"):
        return Result({"columns": [{"name": text[7:], "type": "VARCHAR"}], "rows": [[ctx["version"]]]})
    if low == "select aurora_version()" and ctx["flavor"] == "aurora":
        return Result({"columns": [{"name": "AURORA_VERSION()", "type": "VARCHAR"}], "rows": [["3.05.2"]]})
    if low == "show warnings":
        return Result({"columns": ["Level", "Code", "Message"], "rows": []})
    if m := re.fullmatch(
        r"select\s+(@@[\w.@]+(?:\s+as\s+\w+)?(?:\s*,\s*@@[\w.@]+(?:\s+as\s+\w+)?)*)(?:\s+limit\s+1)?", text, re.I
    ):
        cols, row = [], []
        for item in m.group(1).split(","):
            parts = re.split(r"\s+as\s+", item.strip(), flags=re.I)
            scope, var = re.findall(r"^@@(?:(session|global|local)\.)?(.*)$", parts[0].lower())[0]
            try:
                value = _variable(var, ctx, everywhere=scope == "global")
            except KeyError:
                text = f"Unknown system variable '{var}' (mockkit does not know it; if MySQL has it, give it a stub)"
                return Result({"error": {"code": 1193, "message": text}})
            cols.append({"name": parts[-1] if len(parts) > 1 else parts[0], "type": infer(value)})
            row.append(value)
        return Result({"columns": cols, "rows": [row]})
    return None


class _Session:
    def __init__(self, mock: MysqlMock, endpoint: _Endpoint, sock: socket.socket):
        self.mock, self.endpoint = mock, endpoint
        self.conn = _Conn(sock)
        self.tx = _Transaction()
        self.waiting = False  # for the client's next command: only then is the connection idle
        self.last = mock.clock.elapsed()
        self.closing = ""  # "dropped" or "idle": the server ends this connection, not the client
        self.done = threading.Event()
        self.ctx: dict = {
            "user": "",
            "database": None,
            "prepared": False,
            "version": mock.version,
            "flavor": mock.flavor,
            "endpoint": endpoint,
            "tx": self.tx,
        }
        self.stmts: dict[int, dict] = {}
        self.stmt_ids = itertools.count(1)
        self.nonce = os.urandom(20)
        self.tls_on = False
        self.record: dict = {}

    @property
    def who(self) -> str:
        return f"connection {self.record.get('id')} (user {self.record.get('user')!r})"

    # the server's side of the connection ------------------------------------------------------------------------------
    def ok(self, affected: int = 0, last_id: int = 0, warnings: int = 0) -> None:
        self.conn.write(ok_packet(affected, last_id, warnings, self.tx.status))

    def eof(self, warnings: int = 0) -> None:
        self.conn.write(eof_packet(warnings, self.tx.status))

    def idle_for(self) -> float:
        return self.mock.clock.elapsed() - self.last if self.waiting else 0.0

    def close_from_server(self, idle: bool = False) -> None:
        """Called from another thread; returns when the connection is closed (a statement still running ends later).
        The session's own thread says goodbye: two threads must not use one TLS connection."""
        self.closing = "idle" if idle else "dropped"
        with contextlib.suppress(OSError):  # the client was faster
            how = socket.SHUT_RD if idle else socket.SHUT_RDWR
            socket.socket.shutdown(self.conn.sock, how)  # not SSLSocket's own, which drops the TLS layer
        self.done.wait(1.0)

    def end(self) -> None:
        """The connection is over: what was not committed is rolled back by the server."""
        with self.mock._lock:
            if not self.closing and (lost := self.tx.uncommitted()):
                self.mock._lost.append((self.who, lost))
                self.tx.finish("lost")
            self.tx.finish("rolled back")

    def cut(self, fault: str) -> None:
        """The connection breaks: `connection_reset` sends RST, `empty_response` closes it (FIN)."""
        self.closing = "dropped"
        if fault == "connection_reset":
            self.conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.conn.sock.close()
        raise ConnectionError(fault)

    def run(self) -> None:
        if not self.login_allowed() or not self.handshake():
            return
        while True:
            self.conn.seq = 0
            self.last, self.waiting = self.mock.clock.elapsed(), True
            try:
                packet = self.conn.read()
            except (ConnectionError, OSError):
                if self.closing == "idle":  # MySQL 8.0.24 and later say why before they close
                    self.conn.seq = 0
                    self.conn.write(err_packet(4031, IDLE_TEXT))
                return
            finally:
                self.waiting = False
            if not packet:
                return
            cmd, body = packet[0], packet[1:]
            if cmd == 0x01:  # COM_QUIT
                return
            if cmd == 0x0E:  # COM_PING
                self.ok()
            elif cmd == 0x02:  # COM_INIT_DB
                self.ctx["database"] = body.decode()
                self.ok()
            elif cmd == 0x1F:  # COM_RESET_CONNECTION
                self.stmts.clear()
                self.end()  # an open transaction is rolled back, as at the end of a connection
                self.tx.reset()
                self.ok()
            elif cmd == 0x1B:  # COM_SET_OPTION
                self.eof()
            elif cmd == 0x04:  # COM_FIELD_LIST
                self.eof()
            elif cmd == 0x03:
                self.query(body.decode("utf-8", "replace"), None)
            elif cmd == 0x16:
                self.prepare(body.decode("utf-8", "replace"))
            elif cmd == 0x17:
                self.execute(body)
            elif cmd == 0x19:  # COM_STMT_CLOSE: no answer
                self.stmts.pop(int.from_bytes(body[:4], "little"), None)
            elif cmd == 0x1A:  # COM_STMT_RESET
                self.ok()
            elif cmd == 0x18:  # COM_STMT_SEND_LONG_DATA: no answer
                stmt = self.stmts.get(int.from_bytes(body[:4], "little"))
                if stmt is not None:
                    idx = int.from_bytes(body[4:6], "little")
                    stmt.setdefault("long", {}).setdefault(idx, b"")
                    stmt["long"][idx] += body[6:]
            else:
                self.conn.write(err_packet(1047, "Unknown command", "08S01"))

    # handshake -----------------------------------------------------------------------------------------------------
    def login_allowed(self) -> bool:
        """A `connect` stub comes before the greeting: a delay, a closed connection or an error packet."""
        stub = self.mock.login_stub()
        if stub is None:
            return True
        if stub.get("delay"):
            time.sleep(float(stub["delay"]))
        if "fault" not in stub and "error" not in stub:
            return True
        self.record = {"id": next(self.mock._ids), "user": None, "database": None, "tls": False, "plugin": None}
        self.record.update({"fault": stub["fault"]} if "fault" in stub else {"error": stub["error"]["code"]})
        with self.mock._lock:
            self.mock.connections.append(self.record)
        if "fault" in stub:
            self.cut(stub["fault"])
        # before the handshake the client has not said that it understands the SQLSTATE, so the packet has none
        # (dev.mysql.com/doc/dev/mysql-server/latest/page_protocol_basic_err_packet.html)
        error = stub["error"]
        self.conn.write(b"\xff" + struct.pack("<H", error["code"]) + error.get("message", "mockkit error").encode())
        return False

    def handshake(self) -> bool:
        m = self.mock
        caps = LONG_PASSWORD | FOUND_ROWS | LONG_FLAG | CONNECT_WITH_DB | PROTOCOL_41 | TRANSACTIONS | SECURE_CONNECTION
        caps |= MULTI_RESULTS | PS_MULTI_RESULTS | PLUGIN_AUTH | LENENC_AUTH | CONNECT_ATTRS
        if m.tls:
            caps |= SSL_CAP
        conn_id = next(m._ids)
        plugin = m.default_plugin.encode()
        greeting = (
            b"\x0a" + m.version.encode() + b"\x00" + struct.pack("<I", conn_id) + self.nonce[:8] + b"\x00"
            + struct.pack("<H", caps & 0xFFFF) + bytes([255]) + struct.pack("<H", SERVER_STATUS_AUTOCOMMIT)
            + struct.pack("<H", caps >> 16) + bytes([21]) + b"\x00" * 10 + self.nonce[8:] + b"\x00" + plugin + b"\x00"
        )  # fmt: skip
        self.conn.write(greeting)
        first = self.conn.read()
        client_caps = struct.unpack("<I", first[:4])[0]
        if len(first) == 32 and client_caps & SSL_CAP and m.tls and m._material is not None:  # SSLRequest
            self.conn.sock = m._material.context.wrap_socket(self.conn.sock, server_side=True)
            self.tls_on = True
            first = self.conn.read()
        if m.require_tls and not self.tls_on:
            self.conn.write(
                err_packet(
                    3159,
                    "Connections using insecure transport are prohibited while --require_secure_transport=ON.",
                    "HY000",
                )
            )
            return False
        pos = 32
        end = first.index(b"\x00", pos)
        user = first[pos:end].decode()
        pos = end + 1
        if client_caps & LENENC_AUTH:
            auth, pos = read_lenenc_str(first, pos)
        elif client_caps & SECURE_CONNECTION:
            n = first[pos]
            auth, pos = first[pos + 1 : pos + 1 + n], pos + 1 + n
        else:
            end = first.index(b"\x00", pos)
            auth, pos = first[pos:end], end + 1
        auth = auth or b""
        db = None
        if client_caps & CONNECT_WITH_DB and pos < len(first):
            end = first.index(b"\x00", pos)
            db, pos = first[pos:end].decode(), end + 1
        client_plugin = m.default_plugin
        if client_caps & PLUGIN_AUTH and pos < len(first):
            end = first.index(b"\x00", pos) if b"\x00" in first[pos:] else len(first)
            client_plugin = first[pos:end].decode() or client_plugin
        self.ctx["user"], self.ctx["database"] = user, db
        record = {"id": conn_id, "user": user, "database": db, "tls": self.tls_on, "plugin": client_plugin}
        record["instance"] = self.endpoint.instance_id
        self.record = record
        with m._lock:  # before any answer: a client that has the answer may look at the list at once
            m.connections.append(record)
        if not self.authenticate(user, auth, client_plugin):
            return False
        self.ok()
        return True

    def authenticate(self, user: str, auth: bytes, client_plugin: str) -> bool:
        m = self.mock
        denied = err_packet(
            1045, f"Access denied for user '{user}'@'127.0.0.1' (using password: {'YES' if auth else 'NO'})", "28000"
        )
        if not m.users:
            if client_plugin == "caching_sha2_password" and auth:
                self.conn.write(b"\x01\x03")  # fast authentication succeeded
            return True
        cfg = m.users.get(user)
        if cfg is None:
            return self.deny(denied)
        plugin, password = cfg.get("plugin", "mysql_native_password"), cfg.get("password", "")
        if plugin != client_plugin:  # AuthSwitchRequest
            self.conn.write(
                b"\xfe"
                + plugin.encode()
                + b"\x00"
                + (b"" if plugin == "mysql_clear_password" else self.nonce + b"\x00")
            )
            auth = self.conn.read()
        if plugin == "mysql_native_password":
            good = auth == _scramble_native(password, self.nonce)
        elif plugin == "caching_sha2_password":
            good = auth == _scramble_sha2(password, self.nonce)
            if good:
                self.conn.write(b"\x01\x03")
            elif self.tls_on:  # full authentication: the password in clear, only over TLS
                self.conn.write(b"\x01\x04")
                good = self.conn.read().rstrip(b"\x00").decode("utf-8", "replace") == password
            else:  # a real server would ask for its RSA key here; the answer for a wrong password is the same
                good = False
        else:  # mysql_clear_password
            given = auth.rstrip(b"\x00").decode("utf-8", "replace")
            if isinstance(password, dict) and "$iam_token" in password:
                from .rds import iam_token_problem

                want = password["$iam_token"]
                if "host" not in want and "port" not in want:  # then the token is for the address it is used at
                    given = given.replace("localhost:", "127.0.0.1:", 1)
                    want = {**want, "host": "127.0.0.1", "port": self.endpoint.port}
                why = iam_token_problem(given, user, want, m.clock.moments())
                good = why is None
                if why:
                    self.record["iam_problem"] = why  # for the test to read in `connections`
            else:
                good = matches(password, given) if isinstance(password, dict) else given == password
        return good or self.deny(denied)

    def deny(self, packet: bytes) -> bool:
        self.record["denied"] = True  # before the answer, so a client that has it sees the record
        self.conn.write(packet)
        return False

    # statements ----------------------------------------------------------------------------------------------------
    def query(self, sql: str, params: list | None, stmt: dict | None = None) -> None:
        self.ctx["prepared"], self.ctx["params"] = stmt is not None, params
        result = self.mock.answer(sql, self.ctx)
        with self.mock._lock:
            self.tx.follow(bare(sql), self.ctx["call"], result)
        if result is None:
            self.conn.write(err_packet(1105, f"mockkit: no stub matched this statement: {norm(sql)}", "HY000"))
            return
        self.send(result, binary=stmt is not None)

    def send(self, result: Result, binary: bool) -> None:
        stub = result.stub
        if stub.get("delay"):
            time.sleep(float(stub["delay"]))
        fault, after = stub.get("fault"), stub.get("after_rows")
        if fault and after is None:
            self.cut(fault)
        if result.error:
            e = result.error
            self.conn.write(err_packet(e["code"], e.get("message", "mockkit error"), e.get("state")))
        elif not result.columns:
            self.ok(result.affected, result.last_id, result.warnings)
        else:
            self.conn.write(lenenc_int(len(result.columns)))
            for col in result.columns:
                self.conn.write(column_def(col))
            self.eof(result.warnings)
            for row in (result.binary_rows() if binary else result.text_rows())[:after]:
                self.conn.write(row)
            if fault:
                self.cut(fault)
            self.eof(result.warnings)

    def prepare(self, sql: str) -> None:
        sid = next(self.stmt_ids)
        n_params = _count_params(sql)
        shape = self.mock.lookup(sql)
        cols = shape.columns if shape else []
        self.stmts[sid] = {"sql": sql, "n": n_params, "types": None}
        self.conn.write(b"\x00" + struct.pack("<IHHBH", sid, len(cols), n_params, 0, 0))
        if n_params:
            for _ in range(n_params):
                self.conn.write(column_def(column("?", "VARCHAR")))
            self.eof()
        if cols:
            for col in cols:
                self.conn.write(column_def(col))
            self.eof()

    def execute(self, body: bytes) -> None:
        sid = int.from_bytes(body[:4], "little")
        stmt = self.stmts.get(sid)
        if stmt is None:
            self.conn.write(
                err_packet(1243, f"Unknown prepared statement handler ({sid}) given to mysqld_stmt_execute", "HY000")
            )
            return
        n, pos = stmt["n"], 9  # statement id (4), flags (1), iteration count (4)
        params: list = []
        if n:
            bitmap = body[pos : pos + (n + 7) // 8]
            pos += (n + 7) // 8
            bound, pos = body[pos], pos + 1
            if bound == 1:  # the types are sent on the first execution only
                stmt["types"] = [(body[pos + 2 * i], body[pos + 1 + 2 * i]) for i in range(n)]
                pos += 2 * n
            types = stmt["types"] or [(253, 0)] * n
            for i in range(n):
                if bitmap[i // 8] & (1 << (i % 8)):
                    params.append(None)
                elif i in stmt.get("long", {}):
                    params.append(_text_or_bytes(stmt["long"][i]))
                else:
                    value, pos = read_param(body, pos, *types[i])
                    params.append(value)
        stmt.pop("long", None)
        self.query(stmt["sql"], params, stmt)


def read_param(buf: bytes, pos: int, code: int, flag: int) -> tuple[Any, int]:
    """One bound value of COM_STMT_EXECUTE."""
    unsigned = bool(flag & 0x80)
    sizes = {1: "b", 2: "h", 3: "i", 8: "q"}
    if code in sizes:
        fmt = sizes[code].upper() if unsigned else sizes[code]
        size = struct.calcsize(fmt)
        return struct.unpack("<" + fmt, buf[pos : pos + size])[0], pos + size
    if code == 4:
        return round(struct.unpack("<f", buf[pos : pos + 4])[0], 6), pos + 4
    if code == 5:
        return struct.unpack("<d", buf[pos : pos + 8])[0], pos + 8
    if code == 6:  # NULL type
        return None, pos
    if code in (7, 10, 12):
        n = buf[pos]
        pos += 1
        if n == 0:
            return "0000-00-00", pos
        y, mo, d = struct.unpack("<HBB", buf[pos : pos + 4])
        text = f"{y:04d}-{mo:02d}-{d:02d}"
        if n >= 7:
            h, mi, s = buf[pos + 4], buf[pos + 5], buf[pos + 6]
            text += f" {h:02d}:{mi:02d}:{s:02d}"
            if n == 11:
                text += f".{struct.unpack('<I', buf[pos + 7 : pos + 11])[0]:06d}"
        return text, pos + n
    if code == 11:
        n = buf[pos]
        pos += 1
        if n == 0:
            return "00:00:00", pos
        neg, days, h, mi, s = (
            buf[pos],
            struct.unpack("<I", buf[pos + 1 : pos + 5])[0],
            buf[pos + 5],
            buf[pos + 6],
            buf[pos + 7],
        )
        text = f"{'-' if neg else ''}{days * 24 + h:02d}:{mi:02d}:{s:02d}"
        if n == 12:
            text += f".{struct.unpack('<I', buf[pos + 8 : pos + 12])[0]:06d}"
        return text, pos + n
    raw, pos = read_lenenc_str(buf, pos)
    if raw is None:
        return None, pos
    if code == 246:
        return Decimal(raw.decode()), pos
    return _text_or_bytes(raw), pos


def _text_or_bytes(raw: bytes) -> str | bytes:
    """A client sends text and bytes the same way; what is not UTF-8 stays bytes."""
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw
