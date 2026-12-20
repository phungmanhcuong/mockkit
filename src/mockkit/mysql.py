"""A MySQL server for tests: the real wire protocol on 127.0.0.1, answers from JSON stubs.

Any MySQL client connects to it unchanged (PyMySQL, mysql-connector, SQLAlchemy, aiomysql, JDBC, Go, ...). It speaks
protocol 10 with the text protocol (`COM_QUERY`) and the binary protocol (prepared statements), optional TLS,
and three authentication plugins. It does not run SQL: a stub names a statement and gives the result.

Stub keys: `sql` (exact, whitespace and a final `;` ignored) or `sql_regex`, `match` (`params`, `database`, `user`),
`columns`, `rows`, `affected_rows`, `last_insert_id`, `warnings`, `error`, `delay`, `fault`, plus `times`,
`lenient`, `name`, `description`."""

from __future__ import annotations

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
from decimal import Decimal
from typing import Any

from .calllog import CallLog
from .spec import MockError, available, check_operators, matches, unused
from .tlsutil import TlsMaterial

MYSQL_KEYS = {
    "sql",
    "sql_regex",
    "match",
    "columns",
    "rows",
    "affected_rows",
    "last_insert_id",
    "warnings",
    "error",
    "delay",
    "fault",
    "times",
    "lenient",
    "name",
    "description",
    "data_api",
}
FAULTS = {"connection_reset", "empty_response"}
USER_KEYS = {"password", "plugin"}
SERVER_KEYS = {"version", "users", "require_tls", "default_plugin", "flavor", "instance_id", "role"}
FLAVORS = ("mysql", "rds", "aurora")
PLUGINS = ("mysql_native_password", "caching_sha2_password", "mysql_clear_password")

# capability flags
LONG_PASSWORD, FOUND_ROWS, LONG_FLAG, CONNECT_WITH_DB, PROTOCOL_41 = 0x1, 0x2, 0x4, 0x8, 0x200
SSL_CAP, TRANSACTIONS, SECURE_CONNECTION, MULTI_RESULTS, PS_MULTI_RESULTS = 0x800, 0x2000, 0x8000, 0x20000, 0x40000
PLUGIN_AUTH, CONNECT_ATTRS, LENENC_AUTH = 0x80000, 0x100000, 0x200000
SERVER_STATUS_AUTOCOMMIT = 0x0002

TYPES = {  # name -> (wire type code, flags)
    "TINYINT": 1, "SMALLINT": 2, "INT": 3, "FLOAT": 4, "DOUBLE": 5, "TIMESTAMP": 7, "BIGINT": 8, "DATE": 10,
    "TIME": 11, "DATETIME": 12, "JSON": 245, "DECIMAL": 246, "TEXT": 252, "VARCHAR": 253,
}  # fmt: skip
_BINARY_INT = {1: ("<b", 1), 2: ("<h", 2), 3: ("<i", 4), 8: ("<q", 8)}
_HOUSEKEEPING = re.compile(
    r"(set\b.*|begin|start transaction.*|commit|rollback|savepoint\b.*|release savepoint\b.*|rollback to\b.*"
    r"|use\s+\S+|do\b.*|flush\b.*)",
    re.I,
)
_VARIABLES = {
    "max_allowed_packet": 67108864, "auto_increment_increment": 1, "character_set_client": "utf8mb4",
    "character_set_connection": "utf8mb4", "character_set_results": "utf8mb4",
    "collation_connection": "utf8mb4_general_ci",
    "sql_mode": "STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION", "time_zone": "SYSTEM", "system_time_zone": "UTC",
    "transaction_isolation": "REPEATABLE-READ", "tx_isolation": "REPEATABLE-READ", "lower_case_table_names": 0,
    "wait_timeout": 28800, "interactive_timeout": 28800, "net_write_timeout": 60, "license": "GPL",
    "init_connect": "", "query_cache_size": 0, "autocommit": 1, "innodb_lock_wait_timeout": 50,
}  # fmt: skip


def norm(sql: str) -> str:
    """Whitespace collapsed, final `;` dropped: how a statement is compared."""
    return " ".join(sql.split()).rstrip(";").strip()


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


def err_packet(code: int, message: str, state: str = "HY000") -> bytes:
    return b"\xff" + struct.pack("<H", code) + b"#" + state.encode()[:5].ljust(5, b"0") + message.encode()


def eof_packet(warnings: int = 0, status: int = SERVER_STATUS_AUTOCOMMIT) -> bytes:
    return b"\xfe" + struct.pack("<HH", warnings, status)


def column_def(name: str, code: int) -> bytes:
    charset = 45 if code in (253, 252, 245) else 63  # utf8mb4 for text, binary for numbers and dates
    length = {1: 4, 2: 6, 3: 11, 4: 12, 5: 22, 8: 20, 10: 10, 12: 19, 7: 19, 11: 10}.get(code, 1020)
    return (
        lenenc_str(b"def") + lenenc_str(b"") + lenenc_str(b"") + lenenc_str(b"") + lenenc_str(name.encode())
        + lenenc_str(name.encode()) + b"\x0c" + struct.pack("<HIBHB", charset, length, code, 0, 31 if code == 5 else 0)
        + b"\x00\x00"
    )  # fmt: skip


def infer(value: Any) -> int:
    if isinstance(value, bool):
        return 1
    if isinstance(value, int):
        return 8
    if isinstance(value, float):
        return 5
    if isinstance(value, (dict, list)):
        return 245
    return 253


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


def binary_value(v: Any, code: int) -> bytes:
    """One value of a binary-protocol row (prepared statement), for a column of this type."""
    if code in _BINARY_INT:
        fmt, _ = _BINARY_INT[code]
        return struct.pack(fmt, int(v))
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
        self.columns: list[tuple[str, int]] = []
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
                sample = next((r[i] for r in rows if r[i] is not None), None)
                code = infer(sample)
            elif kind.upper() in TYPES:
                code = TYPES[kind.upper()]
            else:
                raise MockError(f"column type {kind!r} is unknown; use one of {sorted(TYPES)}")
            self.columns.append((name, code))
        self.rows = rows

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
                    body += binary_value(v, self.columns[i][1])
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


class MysqlMock:
    """A MySQL server on 127.0.0.1. `host` / `port` once started. Use it as a context manager or through a Kit."""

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
    ):
        self.entries: list[dict] = []
        self.calls: list[dict] = []  # every statement a client sent (housekeeping ones have housekeeping=True)
        self.unmatched: list[dict] = []
        self.why: dict[int, list[str]] = {}
        self.log: CallLog | None = None
        self.tls = bool(tls) or require_tls
        self._material = tls if isinstance(tls, TlsMaterial) else None
        self._owns_material = False
        self.configure(
            users=users,
            **({"version": version} if version else {}),
            require_tls=require_tls,
            default_plugin=default_plugin,
            flavor=flavor,
            instance_id=instance_id,
            role=role,
        )
        self.connections: list[dict] = []  # who connected: user, database, tls, plugin
        self.errors: list[Any] = []
        self._lock = threading.Lock()
        self._server: socketserver.ThreadingTCPServer | None = None
        self._ids = itertools.count(1)
        self.host_read = False
        self.add(entries or [])

    def configure(self, **cfg: Any) -> None:
        """Server settings (`version`, `users`, `require_tls`, `default_plugin`); keys not given stay as they are."""
        check_server(cfg, "configure")
        self.users: dict[str, dict] = cfg.get("users", getattr(self, "users", {}))
        self.version: str = cfg.get("version", getattr(self, "version", "8.0.36-mockkit"))
        self.require_tls: bool = bool(cfg.get("require_tls", getattr(self, "require_tls", False)))
        self.default_plugin: str = cfg.get("default_plugin", getattr(self, "default_plugin", PLUGINS[0]))
        self.flavor: str = cfg.get("flavor", getattr(self, "flavor", "mysql"))
        self.instance_id: str = cfg.get("instance_id", getattr(self, "instance_id", "mockkit-instance-1"))
        self.role: str = cfg.get("role", getattr(self, "role", "writer"))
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
        self.host_read = True
        return "127.0.0.1"

    @property
    def port(self) -> int:
        self.host_read = True
        if self._server is None:
            self.start()
        assert self._server is not None
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return f"mysql://{self.host}:{self.port}"

    @property
    def ca_cert(self) -> str:
        if not self.tls:
            raise MockError("ca_cert: this MySQL server has no TLS; start it with tls=True")
        if self._material is None:
            self.start()
        assert self._material is not None and self._material.ca_file is not None
        return self._material.ca_file

    def start(self) -> MysqlMock:
        if self._server is not None:
            return self
        if self.tls and self._material is None:
            self._material, self._owns_material = TlsMaterial(), True
        mock = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                session = _Session(mock, self.request)
                try:
                    session.run()
                except (ConnectionError, OSError, ssl.SSLError):
                    pass  # a client that hangs up or fails the handshake
                except Exception as exc:  # a bug in mockkit or a bad stub: shown at the end of the test
                    with mock._lock:
                        mock.errors.append(exc)
                finally:
                    session.conn.sock.close()  # the TLS socket is a new object: socketserver closes only the first

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

            def handle_error(self, request: Any, client_address: Any) -> None:  # reported through `errors`
                pass

        self._server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._owns_material and self._material is not None:
            self._material.close()
            self._material, self._owns_material = None, False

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
        req = {
            "sql": text,
            "params": ctx.get("params"),
            "prepared": ctx["prepared"],
            "user": ctx["user"],
            "database": ctx["database"],
        }
        with self._lock:
            hit = next((e for e in self.entries if available(e) and self._fits(e, text, req)), None)
            if hit is None and (result := housekeeping(text, ctx)) is not None:
                self.calls.append({**req, "housekeeping": True})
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


def _fits_params(want: Any, got: list | None) -> bool:
    return got is not None and matches(want, got)


def prepare_stub(e: dict, src: str) -> dict:
    """Check a MySQL stub (keys, shapes, that its rows can be encoded) once, when it is added."""
    if "_src" in e:
        return e
    bad = set(e) - MYSQL_KEYS
    if bad:
        raise MockError(f"{src}: unknown key(s) {sorted(bad)}; allowed {sorted(MYSQL_KEYS)}")
    if ("sql" in e) == ("sql_regex" in e):
        raise MockError(f"{src}: give `sql` (the statement) or `sql_regex`, one of them")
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


def _variable(var: str, ctx: dict) -> Any:
    """A server variable `SELECT @@var` asks for; Aurora and RDS have a few of their own."""
    server = ctx["server"]
    if var == "version":
        return ctx["version"]
    if var == "version_comment":
        return "MySQL Community Server (GPL)" if server["flavor"] == "aurora" else "Source distribution"
    if server["flavor"] == "aurora":
        if var == "aurora_server_id":
            return server["instance_id"]
        if var == "aurora_version":
            return "3.05.2"
        if var == "innodb_read_only":
            return 1 if server["role"] == "reader" else 0
    return {"innodb_read_only": 0, "read_only": 0}.get(var, _VARIABLES.get(var))


def housekeeping(text: str, ctx: dict) -> Result | None:
    """What every client sends around its work (SET, BEGIN, COMMIT, `SELECT @@var`, ...): answered without a stub."""
    low = text.lower()
    if m := re.fullmatch(r"use\s+`?([^`\s]+)`?", text, re.I):
        ctx["database"] = m.group(1)
        return Result({})
    if _HOUSEKEEPING.fullmatch(text):
        return Result({})
    if low == "select 1":
        return Result({"columns": ["1"], "rows": [[1]]})
    if low in ("select database()", "select schema()"):
        return Result({"columns": [{"name": "DATABASE()", "type": "VARCHAR"}], "rows": [[ctx["database"]]]})
    if low in ("select version()", "select @@version"):
        return Result({"columns": [{"name": text[7:], "type": "VARCHAR"}], "rows": [[ctx["version"]]]})
    if low == "select aurora_version()" and ctx["server"]["flavor"] == "aurora":
        return Result({"columns": [{"name": "AURORA_VERSION()", "type": "VARCHAR"}], "rows": [["3.05.2"]]})
    if low == "show warnings":
        return Result({"columns": ["Level", "Code", "Message"], "rows": []})
    if m := re.fullmatch(
        r"select\s+(@@[\w.@]+(?:\s+as\s+\w+)?(?:\s*,\s*@@[\w.@]+(?:\s+as\s+\w+)?)*)(?:\s+limit\s+1)?", text, re.I
    ):
        cols, row = [], []
        for item in m.group(1).split(","):
            parts = re.split(r"\s+as\s+", item.strip(), flags=re.I)
            var = parts[0].lstrip("@").removeprefix("session.").removeprefix("global.").removeprefix("local.")
            value = _variable(var, ctx)
            cols.append(
                {
                    "name": parts[-1] if len(parts) > 1 else parts[0],
                    "type": "BIGINT" if isinstance(value, int) else "VARCHAR",
                }
            )
            row.append(value)
        return Result({"columns": cols, "rows": [row]})
    return None


class _Session:
    def __init__(self, mock: MysqlMock, sock: socket.socket):
        self.mock = mock
        self.conn = _Conn(sock)
        self.ctx: dict = {
            "user": "",
            "database": None,
            "prepared": False,
            "version": mock.version,
            "server": {"flavor": mock.flavor, "instance_id": mock.instance_id, "role": mock.role},
        }
        self.stmts: dict[int, dict] = {}
        self.stmt_ids = itertools.count(1)
        self.nonce = os.urandom(20)
        self.tls_on = False
        self.record: dict = {}

    def run(self) -> None:
        if not self.handshake():
            return
        while True:
            self.conn.seq = 0
            try:
                packet = self.conn.read()
            except ConnectionError:
                return
            if not packet:
                return
            cmd, body = packet[0], packet[1:]
            if cmd == 0x01:  # COM_QUIT
                return
            if cmd == 0x0E:  # COM_PING
                self.conn.write(ok_packet())
            elif cmd == 0x02:  # COM_INIT_DB
                self.ctx["database"] = body.decode()
                self.conn.write(ok_packet())
            elif cmd == 0x1F:  # COM_RESET_CONNECTION
                self.stmts.clear()
                self.conn.write(ok_packet())
            elif cmd == 0x1B:  # COM_SET_OPTION
                self.conn.write(eof_packet())
            elif cmd == 0x04:  # COM_FIELD_LIST
                self.conn.write(eof_packet())
            elif cmd == 0x03:
                self.query(body.decode("utf-8", "replace"), None)
            elif cmd == 0x16:
                self.prepare(body.decode("utf-8", "replace"))
            elif cmd == 0x17:
                self.execute(body)
            elif cmd == 0x19:  # COM_STMT_CLOSE: no answer
                self.stmts.pop(int.from_bytes(body[:4], "little"), None)
            elif cmd == 0x1A:  # COM_STMT_RESET
                self.conn.write(ok_packet())
            elif cmd == 0x18:  # COM_STMT_SEND_LONG_DATA: no answer
                stmt = self.stmts.get(int.from_bytes(body[:4], "little"))
                if stmt is not None:
                    idx = int.from_bytes(body[4:6], "little")
                    stmt.setdefault("long", {}).setdefault(idx, b"")
                    stmt["long"][idx] += body[6:]
            else:
                self.conn.write(err_packet(1047, "Unknown command", "08S01"))

    # handshake -----------------------------------------------------------------------------------------------------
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
        record = {"user": user, "database": db, "tls": self.tls_on, "plugin": client_plugin}
        self.record = record
        with m._lock:  # before any answer: a client that has the answer may look at the list at once
            m.connections.append(record)
        if not self.authenticate(user, auth, client_plugin):
            return False
        self.conn.write(ok_packet())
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

                why = iam_token_problem(given, user, password["$iam_token"])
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
        if result is None:
            self.conn.write(err_packet(1105, f"mockkit: no stub matched this statement: {norm(sql)}", "HY000"))
            return
        self.send(result, binary=stmt is not None)

    def send(self, result: Result, binary: bool) -> None:
        stub = result.stub
        if stub.get("delay"):
            time.sleep(float(stub["delay"]))
        fault = stub.get("fault")
        if fault:
            if fault == "connection_reset":
                self.conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.conn.sock.close()
            raise ConnectionError(fault)
        if result.error:
            e = result.error
            self.conn.write(err_packet(e["code"], e.get("message", "mockkit error"), e.get("state", "HY000")))
        elif not result.columns:
            self.conn.write(ok_packet(result.affected, result.last_id, result.warnings))
        else:
            self.conn.write(lenenc_int(len(result.columns)))
            for name, code in result.columns:
                self.conn.write(column_def(name, code))
            self.conn.write(eof_packet(result.warnings))
            for row in result.binary_rows() if binary else result.text_rows():
                self.conn.write(row)
            self.conn.write(eof_packet(result.warnings))

    def prepare(self, sql: str) -> None:
        sid = next(self.stmt_ids)
        n_params = _count_params(sql)
        shape = self.mock.lookup(sql)
        cols = shape.columns if shape else []
        self.stmts[sid] = {"sql": sql, "n": n_params, "types": None}
        self.conn.write(b"\x00" + struct.pack("<IHHBH", sid, len(cols), n_params, 0, 0))
        if n_params:
            for _ in range(n_params):
                self.conn.write(column_def("?", 253))
            self.conn.write(eof_packet())
        if cols:
            for name, code in cols:
                self.conn.write(column_def(name, code))
            self.conn.write(eof_packet())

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
                    params.append(stmt["long"][i].decode("utf-8", "replace"))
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
    return raw.decode("utf-8", "replace"), pos
