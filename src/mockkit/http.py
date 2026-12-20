"""HTTP stubs served by pytest-httpserver (a real Werkzeug server on 127.0.0.1), so any client library works
unchanged: requests, httpx, urllib3, opensearch-py. mockkit adds only the JSON matching rules on top."""

from __future__ import annotations

import base64
import copy
import gzip
import json
import logging
import os
import re
import socket
import struct
import threading
import time
from typing import Any

from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

from .calllog import CallLog
from .memory import Memory, Unset, jsonable
from .spec import MockError, available, matches, prepare, unused
from .tlsutil import TlsMaterial

SIGV4_SCOPE = re.compile(r"Credential=[^/]+/[0-9]{8}/([^/]+)/([^/]+)/aws4_request")


def sigv4_scope(req: dict) -> tuple[str, str] | None:
    """(region, service) a request is signed for: the Authorization header or a presigned URL; None if unsigned."""
    cred = req["query"].get("X-Amz-Credential", "")
    found = SIGV4_SCOPE.search(req["headers"].get("authorization", "") or f"Credential={cred}/aws4_request")
    return (found.group(1), found.group(2)) if found else None


def sigv4_problem(req: dict, creds: tuple[str, str], now: float | None = None) -> str | None:
    """Why a header-signed request's SigV4 signature is not the one `creds` (access key, secret) would make; None when
    it is. Recomputed as AWS does (canonical request, string to sign, derived key). The request dict holds `_sig`:
    the raw path, raw query string and raw body as they came. A presigned URL (signature in the query) and a request
    with no signature are not checked here."""
    import hashlib
    import hmac
    import time
    from datetime import datetime, timezone
    from urllib.parse import parse_qsl, quote

    heads = req["headers"]
    auth = heads.get("authorization", "")
    found = re.match(
        r"AWS4-HMAC-SHA256 Credential=([^/]+)/([0-9]{8})/([^/]+)/([^/]+)/aws4_request, "
        r"SignedHeaders=([^,]+), Signature=([0-9a-f]+)",
        auth,
    )
    if not found:
        return "the request is not signed with an Authorization header (AWS4-HMAC-SHA256)"
    key_id, day, region, service, signed, signature = found.groups()
    if key_id != creds[0]:
        return f"the access key is {key_id!r}, the test credentials are {creds[0]!r}"
    stamp = heads.get("x-amz-date") or ""
    try:
        made = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return f"x-amz-date {stamp!r} is not a SigV4 timestamp"
    age = (time.time() if now is None else now) - made
    if age > 900:
        return f"the signature is too old ({int(age)} s; AWS accepts 15 minutes)"
    if age < -300:
        return f"the signature is dated {int(-age)} s in the future"
    raw = req["_sig"]
    body_hash = hashlib.sha256(raw["body"]).hexdigest()
    sent_hash = heads.get("x-amz-content-sha256")
    if sent_hash and sent_hash != "UNSIGNED-PAYLOAD" and sent_hash != body_hash:
        return "the body does not match x-amz-content-sha256"
    payload = sent_hash or body_hash
    path = raw["path"] if service == "s3" else quote(raw["path"], safe="/~")
    pairs = sorted(
        (quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in parse_qsl(raw["query"], keep_blank_values=True)
    )
    names = signed.split(";")
    canon_heads = "".join(f"{n}:{' '.join(heads.get(n, '').split())}\n" for n in names)
    canonical = "\n".join([req["method"], path, "&".join(f"{k}={v}" for k, v in pairs), canon_heads, signed, payload])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])

    def mac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    key = mac(mac(mac(mac(("AWS4" + creds[1]).encode(), day), region), service), "aws4_request")
    expected = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return (
            "the signature is not the one the test credentials make for this request "
            "(path, query, headers or secret differ)"
        )
    return None


def _bulk_mismatch(path: str, lines: Any, answer: Any) -> str | None:
    """A `_bulk` answer lists one item per action, in order. A stub that answers fewer or more hides lost documents:
    helpers.bulk reports the 1 success it was told about."""
    if not path.rstrip("/").endswith("/_bulk") or not isinstance(lines, list) or not isinstance(answer, dict):
        return None
    items = answer.get("items")
    if not isinstance(items, list):
        return None
    actions, i = 0, 0
    while i < len(lines):
        line = lines[i]
        op = next(iter(line)) if isinstance(line, dict) and len(line) == 1 else None
        if op not in ("index", "create", "update", "delete"):
            return None  # not a bulk body we understand: say nothing
        actions += 1
        i += 1 if op == "delete" else 2
    if actions != len(items):
        return f"the stub answers {len(items)} item(s) for {actions} action(s); a _bulk answer has one item per action"
    return None


def read_ndjson(raw: bytes) -> list | None:
    """Newline-delimited JSON (OpenSearch `_bulk`, `_msearch`) -> one value per line; None if a line is not JSON.
    A body that is one JSON value is not NDJSON for this purpose (it is `json`)."""
    lines = [x for x in raw.splitlines() if x.strip()]
    if len(lines) < 2:
        return None
    try:
        return [json.loads(x) for x in lines]
    except ValueError:
        return None


def path_regex(template: str) -> re.Pattern:
    """`/users/{user-id}` -> regex for fullmatch. A concrete path matches only itself."""
    parts = re.split(r"(\{[^/{}]+\})", template)
    return re.compile("".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts))


PLACEHOLDER = re.compile(r"\{\{(path|query|json)\.([^{}\s]+)\}\}")


def render(value: Any, entry: dict, req: dict) -> Any:
    """Opt-in templating (`"template": true`): {{path.x}}, {{query.x}}, {{json.a.b}} from the request.
    A string that is only one placeholder takes the value's own type (a number stays a number)."""
    names = re.findall(r"\{([^/{}]+)\}", entry["path"])
    found = re.fullmatch(entry["_rx"].pattern.replace("[^/]+", "([^/]+)"), req["path"])
    source = {
        "path": dict(zip(names, found.groups() if found else (), strict=False)),
        "query": req["query"],
        "json": req["json"],
    }

    def lookup(kind: str, key: str) -> Any:
        node: Any = source[kind]
        for part in key.split(".") if kind == "json" else [key]:
            node = node.get(part) if isinstance(node, dict) else None
        return node

    if isinstance(value, dict):
        return {k: render(v, entry, req) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, entry, req) for v in value]
    if isinstance(value, str):
        whole = PLACEHOLDER.fullmatch(value)
        if whole:
            return lookup(*whole.groups())
        return PLACEHOLDER.sub(lambda m: str(lookup(m.group(1), m.group(2))), value)
    return value


class _QuietFaults(logging.Filter):
    """Werkzeug logs a traceback when it writes to a connection a `connection_reset` fault closed on purpose."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not (msg.startswith("Error on request") and "Invalid file descriptor: -1" in msg)


logging.getLogger("werkzeug").addFilter(_QuietFaults())

_SERVERS = [0]  # mockkit HTTP servers running in this process


class _NoQuery(logging.Filter):
    """While a mockkit server runs, the werkzeug access log line shows no query string: it may hold a secret
    (`?api_key=...`) that mockkit's own messages hide. This also applies to another werkzeug server in the same
    process during that time; only the log line changes, never the request."""

    def filter(self, record: logging.LogRecord) -> bool:
        if _SERVERS[0] and isinstance(record.args, tuple) and record.args and isinstance(record.args[0], str):
            first = re.sub(r"\?[^ \"\x1b]*", "?...", record.args[0])
            record.args = (first, *record.args[1:])
        return True


logging.getLogger("werkzeug").addFilter(_NoQuery())


class _FastStopServer(HTTPServer):
    """pytest-httpserver's server, polling for shutdown every 20 ms instead of socketserver's default 0.5 s:
    stop() took 0.50 s per test before (measured). `thread_target` is its documented extension point."""

    def thread_target(self) -> None:
        assert self.server is not None
        self.server.serve_forever(poll_interval=0.02)


class HttpMock:
    def __init__(
        self,
        entries: list[dict] | None = None,
        tls: bool | TlsMaterial = False,
        sigv4_credentials: tuple[str, str] | None = None,
        require_sigv4: str | None = None,
    ):
        self.sigv4_credentials = sigv4_credentials  # (access key, secret) to verify signatures with; None: scope only
        self.require_sigv4 = require_sigv4  # a service name: every request must be signed for it, or is refused
        self.tls = bool(tls)  # serve HTTPS with a certificate from a throwaway CA (`ca_cert`)
        self._material: TlsMaterial | None = tls if isinstance(tls, TlsMaterial) else None
        self._owns_material = False  # a Kit shares one CA between its servers and closes it itself
        self.entries: list[dict] = []
        self.calls: list[dict] = []
        self.unmatched: list[dict] = []
        self.why: dict[int, list[str]] = {}  # id of an unmatched request -> why each stub for its route said no
        self.contract_violations: list[str] = []
        self.memory = Memory()
        self._lock = threading.Lock()
        self._server: HTTPServer | None = None
        self.url_read = False  # set when anything asks for the server's URL
        self._errors: list[Any] = []  # handler errors of servers already stopped
        self.log: CallLog | None = None  # the Kit's numbered list of AWS and HTTP calls
        self.add(entries or [])

    def add(self, entries: list[dict]) -> None:
        n = len(self.entries)
        for i, e in enumerate(entries):
            e = {k: v if k == "_spec" else copy.deepcopy(v) for k, v in e.items()}  # a stub list can be reused
            if "_src" in e:
                e["_used"] = 0
            prepare(e, "http", f"inline#http[{n + i}]")
            e["_rx"] = path_regex(e["path"])
            self.memory.declare(e)
            with self._lock:
                self.entries.append(e)

    @property
    def url(self) -> str:
        self.url_read = True  # the code was pointed at the server: no "never used the server" hint
        if self._server is None:
            self.start()
        assert self._server is not None
        return self._server.url_for("").rstrip("/")

    def start(self) -> HttpMock:
        if self._server is not None:  # `.url` may have started it already
            return self
        if self.tls and self._material is None:
            self._material, self._owns_material = TlsMaterial(), True
        context = self._material.context if self._material is not None else None
        server = _FastStopServer(host="127.0.0.1", port=0, threaded=True, ssl_context=context)
        server.expect_request(re.compile(".*")).respond_with_handler(self._handle)
        server.start()
        self._server = server
        _SERVERS[0] += 1
        return self

    @property
    def ca_cert(self) -> str:
        """Path of the PEM file of the CA that signed the server's certificate (`tls=True`): hand it to the client
        (`verify=`, `ca_certs=`, `cafile=`) so it checks the certificate instead of skipping the check."""
        if not self.tls:
            raise MockError("ca_cert: this server is plain HTTP; start it with tls=True")
        if self._material is None:
            self.start()
        assert self._material is not None and self._material.ca_file is not None
        return self._material.ca_file

    def raise_handler_errors(self) -> None:
        """An exception inside a stub handler reaches the client only as a 500; surface it in the test."""
        errors = self._errors + self._server_errors()
        if errors:
            raise MockError(f"HTTP stub handler failed: {errors[0]!r}")

    def _server_errors(self) -> list[Any]:
        """pytest-httpserver keeps an AssertionError (so also MockError) apart from other handler errors."""
        return [*self._server.assertions, *self._server.handler_errors] if self._server is not None else []

    def stop(self) -> None:
        if self._server is not None:
            self._errors += self._server_errors()
            self._server.clear()
            self._server.stop()
            self._server = None
            _SERVERS[0] -= 1
            if self._owns_material and self._material is not None:
                self._material.close()
                self._material, self._owns_material = None, False

    def __enter__(self) -> HttpMock:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def unused(self) -> list[str]:
        with self._lock:
            return unused(self.entries)

    def _handle(self, r: Request) -> Response:
        raw = r.get_data()
        if r.headers.get("Content-Encoding", "").lower() == "gzip" and raw:  # e.g. opensearch-py http_compress
            raw = gzip.decompress(raw)
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        query = {k: v[0] if len(v) == 1 else v for k, v in r.args.lists()}
        req = {
            "method": r.method,
            "path": r.path,
            "query": query,
            "json": body,
            "ndjson": read_ndjson(raw) if body is None else None,
            "headers": {k.lower(): v for k, v in r.headers.items()},
            "body": raw.decode("utf-8", "replace"),
            "_sig": {
                "path": (r.environ.get("RAW_URI") or r.environ.get("REQUEST_URI") or r.path).split("?", 1)[0],
                "query": r.query_string.decode("latin-1"),
                "body": raw,
            },
        }
        if self.require_sigv4:
            scope = sigv4_scope(req)
            refused: str | None
            if scope is None or scope[1] != self.require_sigv4:
                refused = f"the request is signed for {scope[1] if scope else 'nothing'}"
            else:
                refused = self._sigv4_problem(req)
            if refused:
                with self._lock:
                    self.calls.append(req)
                    self.contract_violations.append(
                        f"{r.method} {r.path}: require_sigv4={self.require_sigv4!r} refused it: {refused}"
                    )
                return Response(
                    json.dumps(
                        {"message": f"mockkit: this server requires SigV4 for {self.require_sigv4!r}: {refused}"}
                    ),
                    status=403,
                    content_type="application/json",
                )
        hit = None
        with self._lock:  # numbered in the order stubs are matched (concurrent requests)
            logged = self.log.add("http", f"{r.method} {r.path}", req) if self.log is not None else None
            self.calls.append(req)
            for e in self.entries:
                if (
                    e.get("method", "GET").upper() == r.method
                    and self._path(e, r.path)
                    and available(e)
                    and self._match(e, req)
                ):
                    self._keep(e, req)
                    e["_used"] += 1
                    hit = {**e, **{k: self._fill(e[k], e) for k in ("json", "text") if k in e}}  # as known now
                    if logged is not None and self.log is not None:
                        self.log.answered(logged, e.get("name", e["_src"]))
                    break
            if hit is None:
                self.why[id(req)] = [
                    f"  {e.get('name', e['_src'])}: {self._why_not(e, req)}"
                    for e in self.entries
                    if e.get("method", "GET").upper() == r.method and self._path(e, r.path)
                ]
                self.unmatched.append(req)
                if logged is not None and self.log is not None:
                    self.log.answered(logged, None)  # settled: no stub answered
            listing = [f"{e['_src']}: {e.get('method', 'GET')} {e['path']}" for e in self.entries]
        if hit is None:
            return Response(
                json.dumps(
                    {
                        "mockkit": "no stub matched",
                        "method": r.method,
                        "path": r.path,
                        "stubs": listing,
                    }
                ),
                status=501,
                content_type="application/json",
            )
        if hit.get("_spec") is not None:
            from .openapi import check_request

            for problem in check_request(hit["_spec"], r.method, r.path, query, body):
                with self._lock:
                    self.contract_violations.append(f"{r.method} {r.path} breaks the contract: {problem}")
        bulk_problem = _bulk_mismatch(r.path, req["ndjson"], hit.get("json"))
        if bulk_problem:
            with self._lock:
                self.contract_violations.append(f"{r.method} {r.path}: {bulk_problem}")
        if hit.get("delay"):
            time.sleep(float(hit["delay"]))
        if hit.get("fault"):
            return self._fault(r, hit["fault"])
        # recorded/hand-written headers: drop the ones that describe the old body; Content-Type case-insensitive
        headers = {
            k: v
            for k, v in hit.get("headers", {}).items()
            if k.lower() not in ("content-length", "transfer-encoding", "content-encoding", "connection")
        }
        has_type = any(k.lower() == "content-type" for k in headers)
        if "json" in hit:
            body_out = render(hit["json"], hit, req) if hit.get("template") else hit["json"]
            data = json.dumps(body_out).encode()
            if not has_type:
                headers["Content-Type"] = "application/json"
        elif "body_b64" in hit:
            data = base64.b64decode(hit["body_b64"])
        else:
            text = str(hit.get("text", ""))
            data = (render(text, hit, req) if hit.get("template") else text).encode()
            if not has_type:
                headers["Content-Type"] = "text/plain; charset=utf-8"
        return Response(data, status=int(hit.get("status", 200)), headers=headers)

    @staticmethod
    def _fault(r: Request, fault: str) -> Response:
        """Break the connection the way a failing server or network does; the client sees a connection error."""
        sock = r.environ["werkzeug.socket"]
        if fault == "connection_reset":  # RST instead of FIN: SO_LINGER on, timeout 0
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        if fault == "empty_response":
            sock.shutdown(socket.SHUT_RDWR)  # FIN without a byte of response
        else:  # close the descriptor itself: Werkzeug's file wrappers would otherwise keep the connection open
            os.close(sock.detach())
        return Response(b"", status=200)  # never reaches the client

    def _path(self, e: dict, path: str) -> bool:
        if not self.memory.used_in(e["path"]):
            return e["_rx"].fullmatch(path) is not None
        try:
            return path_regex(str(self.memory.resolve(e["path"]))).fullmatch(path) is not None
        except Unset:
            return False

    def _fill(self, value: Any, e: dict) -> Any:
        """Put remembered values into a response."""
        if not self.memory.used_in(value):
            return value
        try:
            return jsonable(self.memory.resolve(value))
        except Unset as unset:
            raise MockError(f"{e['_src']}: the response needs ${{{unset}}}, which no earlier call has set") from None

    def _keep(self, e: dict, req: dict) -> None:
        m = e.get("match", {})
        if self.memory.used_in(m):
            m = self.memory.resolve(m)
        for part in ("json", "json_exact", "query"):
            self.memory.bind(m.get(part), req["json" if part == "json_exact" else part], e["_src"])
        self.memory.bind({k.lower(): v for k, v in m.get("headers", {}).items()}, req["headers"], e["_src"])
        self.memory.remember(e, {k: req[k] for k in ("json", "query", "path", "headers", "body")})

    def _why_not(self, e: dict, req: dict) -> str:
        """Why a stub for this route did not answer: used up, a remembered value not set yet, or the first field
        that differs."""
        from .aws import mismatch

        if not available(e):
            return f"used up (times={e['times']})"
        try:
            m = self._resolved(e.get("match", {}))
        except Unset as unset:
            return f"needs ${{{unset}}}, which no call has set yet"
        return why_http(m, req, mismatch, self._sigv4_problem(req))

    def _resolved(self, m: dict) -> dict:
        """The match with remembered values put in (raises Unset). Query, headers and body are text in a request,
        whatever type was remembered."""
        if not self.memory.used_in(m):
            return m
        m = jsonable(self.memory.resolve(m))
        for part in ("query", "headers"):
            if part in m:
                m[part] = {k: str(v) if isinstance(v, (int, float)) else v for k, v in m[part].items()}
        if "body_contains" in m:
            m["body_contains"] = str(m["body_contains"])
        return m

    def _sigv4_problem(self, req: dict) -> str | None:
        """None when the request carries no signature to check, or the credentials are unknown, or it verifies."""
        creds = self.sigv4_credentials
        if creds is None or not req["headers"].get("authorization", "").startswith("AWS4-HMAC-SHA256"):
            return None
        return sigv4_problem(req, creds)

    def _match(self, e: dict, req: dict) -> bool:
        try:
            m = self._resolved(e.get("match", {}))
        except Unset:
            return False
        heads = {k.lower(): v for k, v in m.get("headers", {}).items()}
        scope = sigv4_scope(req)
        for key, at in (("sigv4_service", 1), ("sigv4_region", 0)):
            if key in m and (scope is None or scope[at] != m[key]):
                return False
        if "sigv4_service" in m and self._sigv4_problem(req):
            return False
        return (
            matches(m.get("query", {}), req["query"])
            and matches(heads, req["headers"])
            and ("json" not in m or matches(m["json"], req["json"]))
            and ("ndjson" not in m or matches(m["ndjson"], req["ndjson"]))
            and ("body_contains" not in m or m["body_contains"] in req["body"])
            and (
                "json_exact" not in m
                or json.dumps(m["json_exact"], sort_keys=True) == json.dumps(req["json"], sort_keys=True)
            )
        )


def why_http(m: dict, req: dict, mismatch: Any, sigv4_why: str | None = None) -> str:
    """First part of an HTTP `match` that the request does not meet, in words."""
    for part in ("query", "json"):
        if part in m and not matches(m[part], req.get(part)):
            return str(mismatch(m[part], req.get(part), f"match.{part}"))
    heads = {k.lower(): v for k, v in m.get("headers", {}).items()}
    if heads and not matches(heads, req["headers"]):
        return str(mismatch(heads, req["headers"], "match.headers"))
    exact = m.get("json_exact")
    if "json_exact" in m and json.dumps(exact, sort_keys=True) != json.dumps(req.get("json"), sort_keys=True):
        return f"match.json_exact: stub wants {exact!r}, request has {req.get('json')!r}"
    if "body_contains" in m and str(m["body_contains"]) not in req.get("body", ""):
        return f"match.body_contains: {m['body_contains']!r} is not in the body"
    if "ndjson" in m and not matches(m["ndjson"], req.get("ndjson")):
        got = req.get("ndjson")
        return (
            str(mismatch(m["ndjson"], got, "match.ndjson"))
            if got is not None
            else "match.ndjson: the body is not NDJSON"
        )
    scope = sigv4_scope(req)
    for key, at in (("sigv4_service", 1), ("sigv4_region", 0)):
        if key in m and (scope is None or scope[at] != m[key]):
            return f"match.{key}: stub wants {m[key]!r}, request has {scope[at] if scope else None!r}"
    if "sigv4_service" in m and sigv4_why:
        return f"match.sigv4_service: {sigv4_why}"
    return "match differs"
