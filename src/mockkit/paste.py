"""A ready-to-paste stub for a call that has none. The request is filled in, the answer is left as `$todo`, and a stub
that still holds `$todo` does not load: an unfinished stub can never make a test pass."""

from __future__ import annotations

import json
import re
from typing import Any

from boto3.dynamodb.types import Binary, TypeDeserializer

from .memory import jsonable

LIMIT = 400  # longest text kept from a request
ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?<![0-9a-zA-Z])[0-9a-f]{8,}(?![0-9a-zA-Z])"
)
SECRET = re.compile(r"secret|token|passw|api[-_]?key|authoriz|credential|cookie|signature|private", re.I)
TODO = {"$todo": "fill in what the service answers"}
_DE = TypeDeserializer()
_TYPES = {"S", "N", "BOOL", "NULL", "M", "L", "SS", "NS", "BS", "B"}


def plain(v: Any) -> Any:
    """Typed DynamoDB values -> plain JSON; what plain JSON cannot hold (sets, binary) only says it was there."""
    if isinstance(v, dict) and len(v) == 1 and next(iter(v)) in _TYPES:
        if next(iter(v)) in ("SS", "NS", "BS", "B"):
            return {"$exists": True}
        if next(iter(v)) == "M":
            return {k: plain(x) for k, x in v["M"].items()}
        if next(iter(v)) == "L":
            return [plain(x) for x in v["L"]]
        got = _DE.deserialize(v)
        return {"$exists": True} if isinstance(got, Binary) else jsonable(got)
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    return [plain(x) for x in v] if isinstance(v, list) else v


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
        if v[:1] in "{[" and SECRET.search(v):  # JSON text that names a secret
            return {"$exists": True}
        if len(v) > LIMIT:
            return {"$exists": True}
        if ID.search(v):
            out, at = "", 0
            for m in ID.finditer(v):
                form = "[0-9a-f-]{36}" if "-" in m.group() else f"[0-9a-f]{{{len(m.group())}}}"
                out, at = out + re.escape(v[at : m.start()]) + form, m.end()
            return {"$regex": f"^{out}{re.escape(v[at:])}$"}
    return v


def aws_stub(service: str, operation: str, request: dict, has_answer: bool) -> dict:
    is_ddb = service == "dynamodb"
    match = tidy(plain(request) if is_ddb else request)
    stub: dict = {"service": service, "operation": operation, "match": match}
    if is_ddb:
        stub["plain"] = True
    if has_answer:
        stub["response"] = dict(TODO)
    return stub


def http_stub(method: str, path: str, query: dict, body: Any) -> dict:
    match = {k: tidy(v) for k, v in (("query", query), ("json", body)) if v}
    stub: dict = {"method": method, "path": path}
    if match:
        stub["match"] = match
    return {**stub, "status": 200, "json": dict(TODO)}


def text(section: str, stub: dict) -> str:
    body = json.dumps({section: [stub]}, indent=2, ensure_ascii=False)
    return f"a stub to start from (check the request, it may hold the bug; then fill in the answer):\n{body}"
