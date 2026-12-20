"""The limits layer (roadmap 3.1, design A): AWS refuses requests over documented sizes and counts, so mockkit does
too, before a stub is chosen and before a call goes to moto.

`data/limits.json` holds one row per rule, with the AWS error, the page it comes from, the date it was read and,
where there is one, the conformance snapshot that shows AWS doing it. Rule kinds: `count` (length of a list or map at
a path), `bytes` (UTF-8 size of a string at a path), `range` (a number outside min..max). Path: dotted names; `*` is
every value of a map. Switch off with `AwsMock(limits=False)` / `Kit(limits=False)`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any


@cache
def rows() -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = {}
    for r in json.loads((Path(__file__).parent / "data" / "limits.json").read_text(encoding="utf-8")):
        out.setdefault((r["service"], r["operation"]), []).append(r)
    return out


def _nodes(value: Any, path: list[str], key: str = "") -> Iterator[tuple[str, Any]]:
    if not path:
        yield key, value
        return
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(value, dict):
            for k, v in value.items():
                yield from _nodes(v, rest, str(k))
    elif isinstance(value, dict) and head in value:
        yield from _nodes(value[head], rest, key)


def _size(value: Any) -> int | None:
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    return None


def check(service: str, operation: str, request: dict) -> dict | None:
    """The error AWS would answer for this request (`code`, `status`, `message`, `rule`), or None."""
    for row in rows().get((service, operation), []):
        for key, node in _nodes(request, row["path"].split(".")):
            got: int | float | None
            if row["rule"] == "count":
                got = len(node) if isinstance(node, (list, dict)) else None
                over = got is not None and got > row["max"]
            elif row["rule"] == "bytes":
                got = _size(node)
                over = got is not None and got > row["max"]
            else:  # range
                got = node if isinstance(node, (int, float)) and not isinstance(node, bool) else None
                over = got is not None and not row.get("min", float("-inf")) <= got <= row["max"]
            if over:
                err = row["error"]
                text = err["message"].replace("{key}", key).replace("{n}", str(got)).replace("{value}", str(got))
                return {
                    "code": err["code"],
                    "status": err["status"],
                    "message": f"{text} (mockkit limit: {row['path']} over {row['max']}; source {row['source']}; "
                    "switch off with limits=False)",
                    "rule": row,
                }
    return None
