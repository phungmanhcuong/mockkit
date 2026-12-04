"""Stub memory: what one stub saw in a request can be used by later stubs, so a flow A -> B -> C is checked end to end.

"match": {"Item": {"pk": {"$regex": "^ORDER#(?P<order_id>o-[0-9a-f]+)$"}}},   a named group remembers its text
"remember": {"order": "Item"}                                                 a path in the request
"match": {"Key": {"pk": "ORDER#${order_id}"}}                                 used in a later match ...
"response": {"Item": "${order}"}                                              ... or a later response
"response": {"Attributes": {"$from": "order", "status": "SHIPPED"}}           with some keys changed
"""

from __future__ import annotations

import base64
import copy
import json
import re
import threading
from decimal import Decimal
from typing import Any

from .spec import MockError, read_json

REF = re.compile(r"\$\{(\w+)\}")
GROUP = re.compile(r"\(\?P<(\w+)>")


class Unset(Exception):
    """A `${name}` was used before any stub remembered it."""


def names_in(entry: dict) -> set[str]:
    """Names an entry can remember: `remember` keys and named groups in its `$regex` matches."""
    found = set(entry.get("remember", {}))

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            if set(v) == {"$regex"}:
                found.update(GROUP.findall(str(v["$regex"])))
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(entry.get("match", {}))
    return found


def refers(v: Any) -> bool:
    """True when the value contains `${name}` or `$from` anywhere."""
    if isinstance(v, str):
        return REF.search(v) is not None
    if isinstance(v, dict):
        return "$from" in v or any(map(refers, v.values()))
    return isinstance(v, list) and any(map(refers, v))


def has_from(v: Any) -> bool:
    if isinstance(v, dict):
        return "$from" in v or any(map(has_from, v.values()))
    return isinstance(v, list) and any(map(has_from, v))


def dig(value: Any, path: str, src: str) -> Any:
    """Follow `Item.pk` or `MessageBody.order_id` (text that holds JSON is read on the way)."""
    for part in path.split("."):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise MockError(f"{src}: `remember` path {path!r}: no {part!r} in the request")
    return value


def jsonable(v: Any) -> Any:
    """Numbers remembered from DynamoDB are Decimal; HTTP bodies need plain JSON numbers."""
    if isinstance(v, Decimal):
        return int(v) if v.is_finite() and v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: jsonable(x) for k, x in v.items()}
    if isinstance(v, (bytes, bytearray)):
        return base64.b64encode(v).decode()
    if isinstance(v, (set, frozenset)):
        return sorted(map(jsonable, v), key=lambda x: (type(x).__name__, x))
    return [jsonable(x) for x in v] if isinstance(v, list) else v


class Memory:
    """One per Kit. Holds one value per name; only names some stub can remember are treated as references."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.values: dict[str, Any] = {}
        self.origin: dict[str, str] = {}
        self._lock = threading.RLock()  # AWS calls and HTTP server threads share one memory

    def declare(self, entry: dict) -> None:
        self.names |= names_in(entry)

    def used_in(self, v: Any) -> bool:
        return (bool(self.names) and refers(v)) or has_from(v)

    def get(self, name: str) -> Any:
        with self._lock:
            if name not in self.values:
                raise Unset(name)
            return copy.deepcopy(self.values[name])

    def resolve(self, v: Any) -> Any:
        if isinstance(v, str):
            whole = REF.fullmatch(v)
            if whole and whole.group(1) in self.names:
                return self.get(whole.group(1))
            return REF.sub(lambda m: str(self.get(m.group(1))) if m.group(1) in self.names else m.group(0), v)
        if isinstance(v, dict):
            if "$from" in v:
                if v["$from"] not in self.names:
                    raise MockError(f"`$from`: no stub remembers {v['$from']!r}; known names: {sorted(self.names)}")
                base = self.get(v["$from"])
                if not isinstance(base, dict):
                    raise MockError(f"`$from`: {v['$from']!r} is {base!r}, not an object")
                return {**base, **{k: self.resolve(x) for k, x in v.items() if k != "$from"}}
            return {k: self.resolve(x) for k, x in v.items()}
        return [self.resolve(x) for x in v] if isinstance(v, list) else v

    def put(self, name: str, value: Any, src: str) -> None:
        with self._lock:
            self.values[name] = copy.deepcopy(value)
            self.origin[name] = src

    def bind(self, expected: Any, actual: Any, src: str) -> None:
        """Keep the named groups of every `$regex` that matched. One name holds one value per test."""
        if isinstance(expected, dict) and set(expected) == {"$regex"}:
            m = re.search(expected["$regex"], actual) if isinstance(actual, str) else None
            for name, text in (m.groupdict() if m else {}).items():
                if text is None:
                    continue
                with self._lock:
                    if self.values.get(name, text) != text:
                        raise MockError(
                            f"{src}: {name!r} is already {self.values[name]!r} (from {self.origin[name]}) and would "
                            f"become {text!r}; stub memory holds one value per name, use moto for several at once"
                        )
                    self.put(name, text, src)
        elif isinstance(expected, dict) and set(expected) == {"$json"}:
            self.bind(expected["$json"], read_json(actual), src)
        elif isinstance(expected, dict) and set(expected) == {"$either"}:  # plain $regex: text or a number
            from .spec import matches

            for option in expected["$either"]:
                if matches(option, actual):
                    self.bind(option, actual, src)
                    break
        elif isinstance(expected, dict) and isinstance(actual, dict):
            for k, v in expected.items():
                self.bind(v, actual.get(k), src)
        elif isinstance(expected, list) and isinstance(actual, list):
            for a, b in zip(expected, actual, strict=False):
                self.bind(a, b, src)

    def remember(self, entry: dict, request: Any) -> None:
        found = {name: dig(request, path, entry["_src"]) for name, path in entry.get("remember", {}).items()}
        for name, value in found.items():  # all paths exist: keep all of them
            self.put(name, value, entry["_src"])
