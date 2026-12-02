"""Mock files: load, check keys, resolve `response_file` + `merge`, partial matching."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any


class MockError(AssertionError):
    """A stub is wrong, missing or unused. Subclasses AssertionError so pytest shows it as a test failure."""


AWS_KEYS = {
    "service",
    "operation",
    "match",
    "response",
    "error",
    "times",
    "plain",
    "response_file",
    "merge",
    "from_document",
    "features",
    "description",
}
HTTP_KEYS = {
    "method",
    "path",
    "match",
    "status",
    "json",
    "text",
    "body_b64",
    "headers",
    "delay",
    "times",
    "response_file",
    "merge",
    "description",
}
TOP_KEYS = {"aws", "http", "openapi", "description", "$schema"}


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 JSON merge patch: dicts merge, null deletes, anything else replaces."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = merge_patch(out.get(k), v)
    return out


def load(path: str | Path) -> dict:
    """Read one mock file. Every entry gets `_src` (file#section[i]) and `_dir` (for relative paths)."""
    p = Path(path)
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise MockError(f"mock file {p}: {e}") from None
    bad = set(doc) - TOP_KEYS
    if bad:
        raise MockError(f"{p}: unknown top-level key(s) {sorted(bad)}; allowed {sorted(TOP_KEYS)}")
    for section in ("aws", "http"):
        for i, entry in enumerate(doc.get(section, [])):
            prepare(entry, section, f"{p.name}#{section}[{i}]", p.parent)
    return doc


def prepare(e: dict, section: str, src: str, base: Path = Path(".")) -> dict:
    """Check an entry's keys and resolve `response_file` (+ `merge`). Idempotent."""
    if "_src" in e:
        return e
    allowed = AWS_KEYS if section == "aws" else HTTP_KEYS
    bad = set(e) - allowed
    if bad:
        raise MockError(f"{src}: unknown key(s) {sorted(bad)}; allowed {sorted(allowed)}")
    need = ("service", "operation") if section == "aws" else ("path",)
    if any(k not in e for k in need):
        raise MockError(f"{src}: needs {need}")
    if "response_file" in e:
        rf = "response" if section == "aws" else "json"
        e[rf] = merge_patch(json.loads((base / e["response_file"]).read_text()), e.get("merge", {}))
    elif "merge" in e:
        raise MockError(f"{src}: `merge` needs `response_file`")
    e["_src"], e["_dir"], e["_used"] = src, base, 0
    return e


def matches(expected: Any, actual: Any) -> bool:
    """Partial match: every key in `expected` must be in `actual` with a matching value; lists match item by item."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and matches(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(map(matches, expected, actual))
    return bool(expected == actual)


def available(entry: dict) -> bool:
    return entry.get("times") is None or entry["_used"] < entry["times"]


def unused(entries: list[dict]) -> list[str]:
    return [e["_src"] for e in entries if e["_used"] == 0]
