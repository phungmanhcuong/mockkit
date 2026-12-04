"""A ready-to-paste stub for a call that has none. The request is filled in, the answer is left as `$todo`, and a stub
that still holds `$todo` does not load: an unfinished stub can never make a test pass."""

from __future__ import annotations

import json
import re
from typing import Any

from boto3.dynamodb.types import TypeDeserializer
from botocore.model import Shape

from .memory import jsonable

LIMIT = 400  # longest text kept from a request
ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?<![0-9a-zA-Z])[0-9a-f]{8,}(?![0-9a-zA-Z])"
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
            return {"$json": tidy(inner, key)}
        if STAMP.match(v):
            return {"$regex": STAMP_RX}
        if ID.search(v):
            out, at = "", 0
            for m in ID.finditer(v):
                form = "[0-9a-f-]{36}" if "-" in m.group() else f"[0-9a-f]{{{len(m.group())}}}"
                out, at = out + re.escape(v[at : m.start()]) + form, m.end()
            return {"$regex": f"^{out}{re.escape(v[at:])}$"}
    return v


def _json_text(v: str) -> Any:
    """A JSON object or list held in a string (an SQS message body), unless it has `$` keys mockkit would read as
    operators."""
    if v[:1] not in "{[":
        return None
    try:
        inner = json.loads(v)
    except ValueError:
        return None
    if not isinstance(inner, (dict, list)) or '"$' in v:
        return None
    return inner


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


def http_stub(method: str, path: str, query: dict, body: Any) -> dict:
    match = {k: tidy(v) for k, v in (("query", query or None), ("json", body)) if v is not None}
    stub: dict = {"method": method, "path": path}
    if match:
        stub["match"] = match
    return {**stub, "status": 200, "json": dict(TODO)}


def text(section: str, stub: dict) -> str:
    body = json.dumps({section: [stub]}, indent=2, ensure_ascii=False)
    return f"a stub to start from (check the request, it may hold the bug; then fill in the answer):\n{body}"
