"""A ready-to-paste stub for a call that has none. The request is filled in, the answer is left as `$todo`, and a stub
that still holds `$todo` does not load: an unfinished stub can never make a test pass."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from boto3.dynamodb.types import TypeDeserializer
from botocore.model import Shape

from .memory import jsonable
from .spec import MockError

LIMIT = 400  # longest text kept from a request
# a random id: a UUID (any case), or 8+ hex characters with at least one letter; digits only (an account id, a date)
# are kept exact, since a pattern would also accept another account or day
ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|(?<![0-9a-zA-Z])(?=[0-9a-f]*[a-f])[0-9a-f]{8,}(?![0-9a-zA-Z])"
)
_WORDS = "secret|token|passw|api[-_]?key|authoriz|credential|cookie|signature|private"
SECRET = re.compile(_WORDS, re.I)
# a secret inside text: JSON or form fields, URL parameters, login headers, user:password@ in a URL
IN_TEXT = re.compile(
    rf"(?:{_WORDS})[\w-]*[\"']?\s*[=:]\s*\S|\b(?:bearer|basic)\s+\S{{6,}}|://[^/\s:@]+:[^/\s@]+@", re.I
)
TODO = {"$todo": "fill in what the service answers"}
# a timestamp changes on every run, so an exact copy breaks the next run; a plain date may be a business date: kept
STAMP_RX = r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?$"
STAMP = re.compile(STAMP_RX)
_DE = TypeDeserializer()


def plain(shape: Shape | None, v: Any) -> Any:
    """Typed DynamoDB values -> plain JSON; what plain JSON cannot hold (sets, binary) only says it was there."""
    if shape is None:
        return v
    if shape.name == "AttributeValue" and isinstance(v, dict) and len(v) == 1:
        kind, value = next(iter(v.items()))
        if kind in ("SS", "NS", "BS", "B"):
            return {"$exists": True}
        if kind == "M":
            return {k: plain(shape, x) for k, x in value.items()}
        if kind == "L":
            return [plain(shape, x) for x in value]
        return jsonable(_DE.deserialize(v))
    if isinstance(v, dict):
        members = getattr(shape, "members", None)
        return {
            k: plain(members.get(k) if members is not None else getattr(shape, "value", None), x) for k, x in v.items()
        }
    return [plain(getattr(shape, "member", None), x) for x in v] if isinstance(v, list) else v


def tidy(v: Any, key: str = "") -> Any:
    """Hide secrets (also nested under a secret's name), shorten long text, turn random ids into a pattern."""
    if SECRET.search(key) and v is not None and not isinstance(v, bool):
        return {"$exists": True}
    if isinstance(v, dict):
        if any(isinstance(k, str) and k.startswith("$") for k in v):  # mockkit would read these keys as operators
            return {"$exists": True}
        return {k: tidy(x, k) for k, x in v.items()}
    if isinstance(v, list):
        parts = [tidy(x, key) for x in v]
        return {"$exists": True} if {"$exists": True} in parts else parts  # $exists only works for a key
    if isinstance(v, bytes):
        return {"$exists": True}
    if isinstance(v, str):
        if len(v) > LIMIT or IN_TEXT.search(v):
            return {"$exists": True}
        inner = _json_text(v)
        if inner is not None:
            shown = tidy(inner, key)  # a secret found only after decoding (an escaped "\\u0042earer") hides all
            return {"$exists": True} if shown == {"$exists": True} else {"$json": shown}
        if STAMP.match(v):
            return {"$regex": STAMP_RX}
        if ID.search(v):
            out, at = "", 0
            for m in ID.finditer(v):
                g = m.group()
                if "-" in g:
                    form = "[0-9a-f-]{36}" if g == g.lower() else "[0-9A-Fa-f-]{36}"
                else:
                    form = f"[0-9a-f]{{{len(g)}}}"
                out, at = out + re.escape(v[at : m.start()]) + form, m.end()
            return {"$regex": f"^{out}{re.escape(v[at:])}$"}
    return v


def _json_text(v: str) -> Any:
    """A JSON object or list held in a string (an SQS message body), unless it has `$` keys mockkit would read as
    operators."""
    if v.lstrip()[:1] not in "{[":
        return None
    try:
        inner = json.loads(v, parse_constant=_no_constant)
    except ValueError:
        return None
    if not isinstance(inner, (dict, list)) or _dollar_keys(inner):
        return None
    return inner


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")  # NaN and Infinity: not valid JSON, and NaN never equals itself


def _dollar_keys(v: Any) -> bool:
    """Keys mockkit would read as operators, checked after decoding (so an escaped "\\u0024" is caught too)."""
    if isinstance(v, dict):
        return any(isinstance(k, str) and k.startswith("$") for k in v) or any(map(_dollar_keys, v.values()))
    return isinstance(v, list) and any(map(_dollar_keys, v))


def field_names(shape: Shape | None, depth: int = 0) -> str:
    """The answer's first 8 fields, and the fields of a list of records (SQS Messages), so the user knows the names."""
    members = getattr(shape, "members", None)
    if not members:
        return ""
    out = []
    for name, m in list(members.items())[:8]:
        inner = getattr(m, "member", None) if m.type_name == "list" else None
        if depth == 0 and inner is not None and inner.type_name == "structure":
            out.append(f"{name}[{{{field_names(inner, 1)}}}]")
        else:
            out.append(name)
    more = len(members) - 8
    return ", ".join(out) + (f", +{more} more" if more > 0 else "")


def aws_stub(
    service: str, operation: str, request: dict, shape: Shape | None, has_answer: bool, fields: str = ""
) -> dict:
    is_ddb = service == "dynamodb"
    match = tidy(plain(shape, request) if is_ddb else request)
    stub: dict = {"service": service, "operation": operation, "match": match}
    if is_ddb:
        stub["plain"] = True
    if has_answer:
        stub["response"] = {"$todo": TODO["$todo"] + (f"; fields: {fields}" if fields else "")}
    return stub


def http_path(path: str) -> str:
    """A path segment that holds a random id becomes a placeholder (`/orders/{id}`), so the next run still matches."""
    segs = path.split("/")
    taken = {seg[1:-1] for seg in segs if seg.startswith("{") and seg.endswith("}")}
    out, n = [], 0
    for seg in segs:
        if seg and not seg.startswith("{") and "." not in seg and ID.search(seg):  # "x.json": keep the file type
            while True:
                n += 1
                name = "id" if n == 1 else f"id{n}"
                if name not in taken:
                    break
            seg = "{" + name + "}"
        out.append(seg)
    return "/".join(out)


def http_stub(method: str, path: str, query: dict, body: Any) -> dict:
    match = {k: tidy(v) for k, v in (("query", query or None), ("json", body)) if v is not None}
    stub: dict = {"method": method, "path": http_path(path)}
    if match:
        stub["match"] = match
    return {**stub, "status": 200, "json": dict(TODO)}


def text(section: str, stub: dict) -> str:
    body = json.dumps({section: [stub]}, indent=2, ensure_ascii=False)
    return f"a stub to start from (check the request, it may hold the bug; then fill in the answer):\n{body}"


def append_stubs(path: Path, new: dict[str, list[dict]]) -> tuple[int, int]:
    """Add the stubs that are not in the file yet; never change the others. Safe when pytest-xdist workers write the
    same file: a lock file around read-change-write, and the new text replaces the old one in a single step.
    Returns (stubs added, `$todo` left in the file)."""
    with _locked(path):
        old = path.read_text(encoding="utf-8") if path.exists() else None
        doc = json.loads(old) if old is not None else {}
        added = 0
        for section, stubs in new.items():
            have = doc.setdefault(section, [])
            seen = {call_key(x) for x in have}
            for st in stubs:
                text = call_key(st)
                if text not in seen:
                    seen.add(text)
                    have.append(st)
                    added += 1
        for section in [k for k, v in doc.items() if v == [] and k in new]:
            del doc[section]
        if added:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            from .fmt import in_style_of

            tmp.write_text(in_style_of(old, doc), encoding="utf-8", newline="\n")
            for attempt in range(20):  # Windows refuses while another worker has the file open for reading
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt == 19:
                        tmp.unlink(missing_ok=True)
                        raise
                    time.sleep(0.05)
    return added, todo_left(doc)


def todo_left(doc: dict) -> int:
    from .spec import unfinished

    return sum(1 for section in ("aws", "http") for st in doc.get(section, []) if unfinished(st))


def call_key(stub: dict) -> str:
    """Which call a stub is for: the operation or route and its match. A stub the user has started to edit (a name
    added, one field filled) is still the same call. As JSON text, so true and 1 are different values."""
    keys = ("service", "operation", "method", "path", "match")
    return json.dumps({k: stub[k] for k in keys if k in stub}, sort_keys=True)


@contextmanager
def _locked(path: Path, wait: float = 30.0) -> Iterator[None]:
    lock = path.with_name(f".{path.name}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + wait
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.monotonic() > end:
                raise MockError(
                    f"{lock} is still there after {wait:.0f} s; delete it if no test run is writing"
                ) from None
            time.sleep(0.02)
    try:
        yield
    finally:
        os.close(fd)
        os.unlink(lock)
