"""HTTP stubs served by pytest-httpserver (a real Werkzeug server on 127.0.0.1), so any client library works
unchanged: requests, httpx, urllib3, opensearch-py. mockkit adds only the JSON matching rules on top."""

from __future__ import annotations

import base64
import copy
import gzip
import hashlib
import hmac
import itertools
import json
import logging
import os
import re
import socket
import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, quote

import botocore.auth
from botocore.utils import normalize_url_path
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

from .calllog import CallLog
from .clock import Clock
from .memory import Memory, Unset, jsonable
from .opensearch_state import Store, bulk_actions, check_opensearch, computes_bulk, serverless_refusal
from .spec import MockError, available, matches, prepare, replaced, unused
from .tlsutil import TlsMaterial

SIGV4_SCOPE = re.compile(r"([^/\s=]+)/([0-9]{8})/([^/\s]+)/([^/\s]+)/aws4_request")
S3_SIGNING_NAMES = {"s3", "s3express", "s3-outposts", "s3-object-lambda"}  # their path is encoded once, as sent
# x-amz-content-sha256 is "required for all AWS Signature Version 4 requests" (opensearch-service developerguide,
# serverless-clients.html#serverless-signing) and "required for Amazon S3 AWS requests" (reference_sigv-create-...).
NEEDS_CONTENT_HASH = {"aoss", *S3_SIGNING_NAMES}
HEADER_AGE, PRESIGNED_MAX = 900, 604800  # seconds; sigv4-query-string-auth.html: "minimum ... 1, ... maximum is 604800"
SigV4Credentials = tuple[str, str] | tuple[str, str, str]  # access key, secret, and the session token of temporary ones


def sigv4_scope(req: dict) -> tuple[str, str] | None:
    """(region, service) a request is signed for: the Authorization header or a presigned URL; None if unsigned.
    A header of another kind (Bearer, Basic) names no scope, whatever text it holds."""
    auth = req["headers"].get("authorization", "")
    if auth:
        found = re.match(r"AWS4-HMAC-SHA256\s+(?:.*[\s,])?Credential=" + SIGV4_SCOPE.pattern, auth)
    else:
        found = SIGV4_SCOPE.fullmatch(str(req["query"].get("X-Amz-Credential", "")))
    return (found.group(3), found.group(4)) if found else None


SIGNED_WITH_V2 = (
    "it has a Signature Version 2 signature, not Version 4; for S3 make the client with "
    "botocore.config.Config(signature_version='s3v4')"
)


def _sigv4_parts(req: dict) -> dict[str, str] | str:
    """The parts of the signature (Credential, SignedHeaders, Signature, and Date, Expires ... of a presigned URL),
    or in words why the request has none. Never quotes the header: it may hold a real token."""
    auth = req["headers"].get("authorization", "")
    if auth:
        algorithm, _, rest = auth.partition(" ")
        if algorithm == "AWS":
            return SIGNED_WITH_V2
        if algorithm != "AWS4-HMAC-SHA256":
            return "the request is not signed: its Authorization header is not an AWS4-HMAC-SHA256 one"
        pairs = [p.strip().partition("=") for p in rest.split(",")]
        if not all(eq for _, eq, _ in pairs):
            return "the Authorization header has a part that is not key=value"
        need = ["Credential", "SignedHeaders", "Signature"]
        parts = {k: v for k, _, v in pairs if k in need}
        where = "the Authorization header"
    else:
        query = parse_qsl(req["_sig"]["query"], keep_blank_values=True) if "_sig" in req else []
        parts = {k[len("X-Amz-") :]: v for k, v in query if k.startswith("X-Amz-")}
        if not parts and {"AWSAccessKeyId", "Signature"} <= {k for k, _ in query}:
            return SIGNED_WITH_V2
        if not parts.keys() & {"Signature", "Credential", "Algorithm"}:
            return "the request is not signed: no Authorization header and no X-Amz-Signature in the URL"
        need = ["Algorithm", "Credential", "Date", "SignedHeaders", "Signature"]
        where = "the presigned URL"
        if parts.get("Algorithm", "AWS4-HMAC-SHA256") != "AWS4-HMAC-SHA256":
            return "the presigned URL's X-Amz-Algorithm is not AWS4-HMAC-SHA256"
        parts["presigned"] = "yes"
    missing = [k for k in need if not parts.get(k)]
    if missing:
        return f"{where} has no {', '.join(missing)}"
    if not SIGV4_SCOPE.fullmatch(parts["Credential"]):
        return f"the Credential of {where} is not <access key>/<YYYYMMDD>/<region>/<service>/aws4_request"
    if not re.fullmatch(r"[0-9a-f]{64}", parts["Signature"]):
        return f"the Signature of {where} is not 64 lower-case hexadecimal characters"
    return parts


def _sigv4_stamp(parts: dict[str, str], heads: dict[str, str]) -> str:
    """When the request was signed, as YYYYMMDDTHHMMSSZ: X-Amz-Date of the URL or the x-amz-date header; "If we can't
    find an x-amz-date header, then we look for a date header" (reference_sigv-signing-elements.html)."""
    given = parts["Date"] if "presigned" in parts else heads.get("x-amz-date") or heads.get("date", "")
    if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", given):
        return given
    try:
        return parsedate_to_datetime(given).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except (TypeError, ValueError):
        return ""


def _sigv4_too_late(parts: dict[str, str], service: str, age: float) -> str | None:
    """The time rules: 15 minutes for a header, the URL's own X-Amz-Expires for a presigned URL."""
    if age < -300:
        return f"the signature is dated {int(-age)} s in the future"
    if "presigned" not in parts:
        return f"the signature is too old ({int(age)} s; AWS accepts 15 minutes)" if age > HEADER_AGE else None
    expires = parts.get("Expires")
    if expires is None and service not in S3_SIGNING_NAMES:  # AWS's own EC2 example has none
        expires = str(HEADER_AGE)
    if expires is None or not expires.isascii() or not expires.isdigit() or not 1 <= int(expires) <= PRESIGNED_MAX:
        return f"X-Amz-Expires of the presigned URL must be 1 to {PRESIGNED_MAX} seconds, got {expires!r}"
    if age > int(expires):
        return f"the presigned URL expired {int(age) - int(expires)} s ago (X-Amz-Expires={expires})"
    return None


def _sigv4_unsigned(parts: dict[str, str], service: str, heads: dict[str, str]) -> str | None:
    """ "You must include the host header (HTTP/1.1) ..., and any x-amz-* headers in the signature"
    (reference_sigv-create-signed-request.html)."""
    names = parts["SignedHeaders"].split(";")
    if names != sorted(names) or parts["SignedHeaders"] != parts["SignedHeaders"].lower():
        return "SignedHeaders must be lower-case names in alphabetical order"
    if "host" not in names:
        return "the host header is not signed (SignedHeaders must list host)"
    loose = [h for h in sorted(heads) if h.startswith("x-amz-") and h not in names]
    if service not in NEEDS_CONTENT_HASH and "x-amz-content-sha256" in loose:
        # opensearch-py before 3.2 adds it after signing, so refusing it would fail clients in wide use; its value is
        # the last line of the canonical request, so the signature covers it anyway
        loose.remove("x-amz-content-sha256")
    if loose:
        return f"header {loose[0]} was sent but is not signed (SignedHeaders must list every x-amz-* header)"
    if service in NEEDS_CONTENT_HASH and "presigned" not in parts and "x-amz-content-sha256" not in heads:
        return f"the x-amz-content-sha256 header is missing; {service} requires it"
    return None


def _sigv4_payload(parts: dict[str, str], service: str, heads: dict[str, str], body: bytes) -> tuple[str, str | None]:
    """(last line of the canonical request, problem)."""
    real = hashlib.sha256(body).hexdigest()
    sent = heads.get("x-amz-content-sha256") or parts.get("Content-Sha256")
    if sent is None:  # sigv4-query-string-auth.html: "you use a constant string UNSIGNED-PAYLOAD"
        return ("UNSIGNED-PAYLOAD" if "presigned" in parts and service in S3_SIGNING_NAMES else real), None
    s3_only = sent.startswith("STREAMING-") and service in S3_SIGNING_NAMES  # chunks sign themselves: not checked
    if sent == real or s3_only or (sent == "UNSIGNED-PAYLOAD" and service != "aoss"):
        return sent, None
    if sent == "UNSIGNED-PAYLOAD":
        return sent, "x-amz-content-sha256 is UNSIGNED-PAYLOAD; OpenSearch Serverless wants the SHA-256 of the body"
    return sent, "the body does not match x-amz-content-sha256"


def _sigv4_queries(query: str) -> list[str]:
    """The canonical query string as the documentation has it (decoded, then encoded with %20), and as botocore signs
    it (the text of the URL, sorted). They differ for a space sent as `+`, which is what opensearch-py sends."""
    decoded = [(quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in parse_qsl(query, keep_blank_values=True)]
    as_sent = [(k, v) for k, _, v in (p.partition("=") for p in query.split("&") if p)]
    out = []
    for pairs in (decoded, as_sent):
        text = "&".join(f"{k}={v}" for k, v in sorted(pairs) if k != "X-Amz-Signature")
        if text not in out:
            out.append(text)
    return out


def sigv4_problem(
    req: dict, creds: SigV4Credentials | None, now: float | tuple[float, ...] | None = None
) -> str | None:
    """Why AWS would refuse this request's SigV4 signature (Authorization header or presigned URL); None when it is
    the one `creds` (access key, secret, session token) make. Recomputed as AWS does (canonical request, string to
    sign, derived key). The request dict holds `_sig`: the raw path, raw query string and raw body as they came.
    With `creds` None everything is checked that needs no secret. `now` may be several times: see Clock.moments."""
    parts = _sigv4_parts(req)
    if isinstance(parts, str):
        return parts
    heads, raw = req["headers"], req["_sig"]
    key_id, day, region, service, _ = parts["Credential"].split("/")
    if creds is not None and key_id != creds[0]:
        return f"the access key is {key_id!r}, the test credentials are {creds[0]!r}"
    stamp = _sigv4_stamp(parts, heads)
    try:
        made = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return "the request has no date AWS can read (x-amz-date as YYYYMMDDTHHMMSSZ, or an HTTP date header)"
    if stamp[:8] != day:  # reference_sigv-troubleshooting.html, "Credential scope errors"
        return f"the date in the credential scope ({day}) is not the day of the request ({stamp[:8]})"
    payload, wrong_body = _sigv4_payload(parts, service, heads, raw["body"])
    nows = now if isinstance(now, tuple) else (time.time() if now is None else now,)
    problem = (
        _sigv4_too_late(parts, service, min((n - made for n in nows), key=abs))
        or _sigv4_unsigned(parts, service, heads)
        or wrong_body
    )
    if problem or creds is None:
        return problem
    if len(creds) > 2:  # temporary credentials
        token = parts.get("Security-Token") if "presigned" in parts else heads.get("x-amz-security-token")
        if token != creds[2]:
            kind = "no session token" if not token else "another session token than the test credentials"
            return f"the request has {kind} (x-amz-security-token)"
    path = raw["path"]
    if service not in S3_SIGNING_NAMES:  # normalised, and encoded once more than it was sent (botocore's SigV4Auth)
        path = quote(normalize_url_path(path), safe="/~")
    names = parts["SignedHeaders"].split(";")
    canon_heads = "".join(f"{n}:{' '.join(heads.get(n, '').split())}\n" for n in names)

    def mac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    key = mac(mac(mac(mac(("AWS4" + creds[1]).encode(), day), region), service), "aws4_request")
    signature = parts["Signature"]
    for query in _sigv4_queries(raw["query"]):
        canonical = "\n".join([req["method"], path, query, canon_heads, parts["SignedHeaders"], payload])
        scope = f"{day}/{region}/{service}/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
        expected = mac(key, to_sign).hex()
        if not hmac.compare_digest(expected, signature):
            continue
        return None
    absent = [n for n in names if n not in heads]
    return (
        "the signature is not the one the test credentials make for this request "
        "(path, query, headers or secret differ)" + (f"; signed header {absent[0]} was not sent" if absent else "")
    )


def _bulk_mismatch(req: dict, answer: Any) -> str | None:
    """A `_bulk` answer lists one item per action, in order. A stub that answers fewer or more hides lost documents:
    helpers.bulk reports the 1 success it was told about."""
    if not req["path"].rstrip("/").endswith("/_bulk") or not isinstance(answer, dict):
        return None
    items, lines = answer.get("items"), bulk_actions(req)
    if not isinstance(items, list) or lines is None:  # not a bulk body we understand: say nothing
        return None
    actions = len(lines)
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


class _Signer:
    """botocore signs at the test's clock while a server that checks signatures runs: after `clock.advance()` a request
    signed now would else look as old as one the code kept. Every signer built on botocore (opensearch-py, boto3) asks
    `botocore.auth.get_current_datetime`; a botocore without it is left alone."""

    def __init__(self) -> None:
        self._servers: list[HttpMock] = []  # innermost last
        self._lock = threading.Lock()
        self._original: Any = None

    def follow(self, server: HttpMock) -> None:
        with self._lock:
            if server.clock is None or not hasattr(botocore.auth, "get_current_datetime"):
                return
            if not self._servers:
                self._original = botocore.auth.get_current_datetime
                botocore.auth.get_current_datetime = self._now
            self._servers.append(server)

    def leave(self, server: HttpMock) -> None:
        with self._lock:
            if server in self._servers:
                self._servers.remove(server)
                if not self._servers:
                    botocore.auth.get_current_datetime = self._original

    def _now(self, *args: Any, **kwargs: Any) -> datetime:
        now: datetime = self._original(*args, **kwargs)
        for server in reversed(list(self._servers)):
            if server.clock is not None and (server.require_sigv4 or server.sigv4_credentials):
                return now if server.clock.is_frozen else now + timedelta(seconds=server.clock.elapsed())
        return now


_SIGNER = _Signer()
SETTINGS = ("require_sigv4", "sigv4_credentials", "opensearch")  # server-wide keys of a mock file


def check_settings(doc: dict, src: str) -> dict[str, Any]:
    """The server-wide settings in a mock file, checked, as HttpMock takes them."""
    out: dict[str, Any] = {}
    if "require_sigv4" in doc:
        out["require_sigv4"] = doc["require_sigv4"]
        if not isinstance(doc["require_sigv4"], str) or not doc["require_sigv4"].strip():
            raise MockError(f"{src}: `require_sigv4` is a service signing name such as 'es', 'aoss' or 's3'")
    if "sigv4_credentials" in doc:
        given = doc["sigv4_credentials"]
        names = ("access_key", "secret_key", "session_token")
        if isinstance(given, dict):
            bad = sorted(set(given) - set(names))
            values = [given.get(n) for n in names[: 3 if "session_token" in given else 2]]
        else:
            bad, values = [], list(given) if isinstance(given, (list, tuple)) else []
        if bad or len(values) not in (2, 3) or not all(isinstance(v, str) and v for v in values):
            raise MockError(f"{src}: `sigv4_credentials` needs access_key and secret_key (and may have session_token)")
        out["sigv4_credentials"] = tuple(values)
    if "opensearch" in doc:
        out["opensearch"] = check_opensearch(doc["opensearch"], src)
    return out


class HttpMock:
    def __init__(
        self,
        entries: list[dict] | None = None,
        tls: bool | TlsMaterial = False,
        sigv4_credentials: SigV4Credentials | None = None,
        require_sigv4: str | None = None,
        opensearch: dict | None = None,
    ):
        self.sigv4_credentials: SigV4Credentials | None = None  # to verify signatures with; None: scope only
        self.require_sigv4: str | None = None  # a service name: every request must be signed for it, or is refused
        self.serverless: str | None = None  # the collection type; None: not OpenSearch Serverless
        self.store: Store | None = None  # documents and search contexts (`opensearch={"store": ...}`)
        self.clock: Clock | None = None  # the Kit's
        self._set_by: dict[str, tuple[str, Any]] = {}  # setting -> (who set it, value)
        self._auto_ids = itertools.count(1)  # for documents a `_bulk` or the store gives an id
        args = {"sigv4_credentials": sigv4_credentials, "require_sigv4": require_sigv4, "opensearch": opensearch}
        self.configure({k: v for k, v in args.items() if v is not None}, "")
        self.tls = bool(tls)  # serve HTTPS with a certificate from a throwaway CA (`ca_cert`)
        self._material: TlsMaterial | None = tls if isinstance(tls, TlsMaterial) else None
        self._owns_material = False  # a Kit shares one CA between its servers and closes it itself
        self.entries: list[dict] = []
        self.calls: list[dict] = []
        self.unmatched: list[dict] = []
        self.meetings: list[Any] = []  # races.Meeting: requests that wait for each other
        self.why: dict[int, list[str]] = {}  # id of an unmatched request -> why each stub for its route said no
        self.contract_violations: list[str] = []
        self.memory = Memory()
        self._lock = threading.Lock()
        self._server: HTTPServer | None = None
        self.url_read = False  # set when anything asks for the server's URL
        self._errors: list[Any] = []  # handler errors of servers already stopped
        self.log: CallLog | None = None  # the Kit's numbered list of AWS and HTTP calls
        self.add(entries or [])

    def configure(self, doc: dict, src: str) -> None:
        """Take the server-wide settings of a mock file (`require_sigv4`, `sigv4_credentials`, `opensearch`). One given
        as an argument (Kit, marker) wins over a file's; two files that disagree are an error."""
        new = {}
        for key, value in check_settings(doc, src or "HttpMock").items():
            by, old = self._set_by.get(key, (src, value))
            if by and old != value:
                raise MockError(f"{src}: `{key}` differs from the one in {by}; keep it in one file")
            if key not in self._set_by:
                new[key] = value
        for key, value in new.items():
            self._set_by = {**self._set_by, key: (src, value)}  # a new dict: a Kit can put the old one back
            if key == "opensearch":
                self.serverless = value["serverless"]
                if value["store"] is not None:
                    self.store = Store(value["store"], self.now, self._auto_ids, elapsed=self.elapsed)
            else:
                setattr(self, key, value)

    def now(self) -> float:
        """Seconds since the epoch: the real time, or `kit.clock` when the test moved it. A clock that was only advanced
        still counts from 1970, so its distance from there is added to the real time (not inside `clock.frozen()`, where
        `time.time()` is the clock already)."""
        moved = self.clock.timestamp() if self.clock is not None else 0.0
        frozen = self.clock is not None and self.clock.is_frozen
        return moved if frozen or moved > 1e9 else time.time() + moved

    def elapsed(self) -> float:
        """Seconds the test moved the clock. What runs out on it (a point in time) does not see the first `clock.set()`,
        which only chooses the date."""
        return self.clock.elapsed() if self.clock is not None else 0.0

    def _moments(self) -> tuple[float, ...]:
        """ "Now" for the date of a signature: see Clock.moments."""
        return self.clock.moments() if self.clock is not None else (time.time(),)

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
        _SIGNER.follow(self)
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
            _SIGNER.leave(self)
            if self._owns_material and self._material is not None:
                self._material.close()
                self._material, self._owns_material = None, False

    def __enter__(self) -> HttpMock:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def unused(self) -> list[str]:
        with self._lock:
            return unused(self.entries) + [
                f"{e['_src']}: bulk_errors[{i}] fits no action of the _bulk requests"
                for e in self.entries
                if e["_used"] and not e.get("lenient")
                for i, err in enumerate(e.get("bulk_errors", []))
                if "_hit" not in err
            ]

    def _handle(self, r: Request) -> Response:
        wire = raw = r.get_data()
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
                "body": wire,  # as signed: before a gzip body is unpacked
            },
        }
        if self.require_sigv4:
            scope = sigv4_scope(req)
            refused = sigv4_problem(req, self.sigv4_credentials, self._moments())
            if refused is None and scope is None:
                refused = "the request names more than one X-Amz-Credential"
            if scope is not None and scope[1] != self.require_sigv4:
                refused = f"the request is signed for {scope[1]}"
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
            fixed = self._before_stubs(req)
            for e in self.entries if fixed is None else []:
                if available(e) and self._takes(e, req):
                    self._keep(e, req)
                    replaced(self.entries, e, lambda x: self._takes(x, req))
                    e["_used"] += 1
                    hit = {**e, **{k: self._fill(e[k], e) for k in ("json", "text") if k in e}}  # as known now
                    if computes_bulk(hit):
                        self._compute_bulk(hit, req)
                    if self.store is not None:
                        self.store.learn(req, hit.get("json"), int(hit.get("status", 200)))
                    if logged is not None and self.log is not None:
                        self.log.answered(logged, e.get("name", e["_src"]))
                    break
            reason = None
            if hit is None and fixed is None and self.store is not None:
                stored = self.store.answer(req, self.serverless)
                if isinstance(stored, str):
                    reason = f"  opensearch store: {stored}"
                elif stored is not None:
                    fixed = (*stored, "opensearch store")
            if fixed is not None and logged is not None and self.log is not None:
                self.log.answered(logged, fixed[2])
            if hit is None and fixed is None:
                self.why[id(req)] = [
                    f"  {e.get('name', e['_src'])}: {self._why_not(e, req)}"
                    for e in self.entries
                    if e.get("method", "GET").upper() == r.method and self._path(e, r.path)
                ] + ([reason] if reason else [])
                self.unmatched.append(req)
                if logged is not None and self.log is not None:
                    self.log.answered(logged, None)  # settled: no stub answered
            listing = [f"{e['_src']}: {e.get('method', 'GET')} {e['path']}" for e in self.entries]
        if logged is not None and (hit is not None or fixed is not None):
            for m in self.meetings:
                m.hold(logged)
        if fixed is not None:
            return Response(json.dumps(fixed[1]), status=fixed[0], content_type="application/json")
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
        bulk_problem = _bulk_mismatch(req, hit.get("json"))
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

    def _before_stubs(self, req: dict) -> tuple[int, dict, str] | None:
        """What OpenSearch refuses whatever the stubs say: an API that Serverless does not have, a search on a point in
        time or scroll that is not open."""
        if self.serverless is not None and (no := serverless_refusal(req, self.serverless)):
            return (*no, "opensearch serverless")
        if self.store is not None and (gone := self.store.refusal(req)):
            return (*gone, "opensearch store")
        return None

    def _compute_bulk(self, hit: dict, req: dict) -> None:
        """The answer of a `_bulk` stub without items: one item per action, in order, errors where the stub says."""
        store = self.store or Store({}, self.now, self._auto_ids, assume=True)
        answer = store.bulk(req, hit.get("bulk_errors", []), self.serverless)
        if isinstance(answer, str):
            raise MockError(f"{hit['_src']}: {answer}")
        if answer is not None:
            hit["status"], body = answer
            hit["json"] = {**(hit.get("json") or {}), **body}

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
        """Why the signature is not a good one; None when it is, or when the credentials are unknown."""
        if self.sigv4_credentials is None:
            return None
        return sigv4_problem(req, self.sigv4_credentials, self._moments())

    def _takes(self, e: dict, req: dict) -> bool:
        same = e.get("method", "GET").upper() == req["method"] and self._path(e, req["path"])
        return same and self._match(e, req)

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
