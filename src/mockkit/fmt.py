"""Mock files on fewer lines: what fits on a line stays on it. The JSON is the same, with its key order and the way its
numbers are written."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from .spec import TOP_KEYS, MockError, read_text

WIDTH = 118
SKIPPED = {"node_modules", "__pycache__", "site-packages"}
SECTIONS = ("aws", "http", "mysql")  # always one stub or more below the other, for readable diffs


class _Number(str):
    """A number as it was written: 1.10 stays 1.10, and 20 digits stay 20 digits."""


def _pairs(text: str) -> Any:
    """The JSON value with numbers as written; an object is a list of pairs in a tuple, so key order counts."""

    def constant(name: str) -> Any:
        raise ValueError(f"{name} is not JSON")

    return json.loads(
        text, object_pairs_hook=lambda p: ("{", p), parse_int=_Number, parse_float=_Number, parse_constant=constant
    )


def dumps(value: Any) -> str:
    """A mock document as text."""
    return pretty(json.dumps(value, ensure_ascii=False))


def pretty(text: str) -> str:
    value = _pairs(text)
    out = _lines(value, 0, 0, True) + "\n"
    if _pairs(out) != value:
        raise AssertionError("the text would not be the same JSON")
    return out


def _string(v: str) -> str:
    text = json.dumps(v, ensure_ascii=False)
    try:
        text.encode()
    except UnicodeEncodeError:  # half of a surrogate pair can only be written as an escape
        text = json.dumps(v)
    return text


def _short(v: Any) -> str:
    if isinstance(v, _Number):
        return str(v)
    if isinstance(v, tuple):
        return "{" + ", ".join(f"{_string(k)}: {_short(x)}" for k, x in v[1]) + "}"
    if isinstance(v, list):
        return "[" + ", ".join(map(_short, v)) + "]"
    return _string(v) if isinstance(v, str) else json.dumps(v)


def _lines(v: Any, indent: int, before: int, top: bool = False) -> str:
    """`before`: what stands on the line already, the key too."""
    line = _short(v)
    inside = v[1] if isinstance(v, tuple) else v
    if not isinstance(v, (tuple, list)) or not inside or (not top and before + len(line) + 1 <= WIDTH):
        return line
    pad, out = " " * (indent + 2), []
    for x in inside:
        if isinstance(v, tuple):
            key = f"{_string(x[0])}: "
            section = top and x[0] in (*SECTIONS, "cases") and isinstance(x[1], list)
            out.append(pad + key + _lines(x[1], indent + 2, indent + 2 + len(key), section))
        else:
            out.append(pad + _lines(x, indent + 2, indent + 2))
    a, b = "{}" if isinstance(v, tuple) else "[]"
    return a + "\n" + ",\n".join(out) + "\n" + " " * indent + b


def is_mock_file(path: Path) -> bool:
    """A mock file or a file of cases, told by what is in it: other JSON next to them is data, and stays as it is."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    if path.name.endswith(".cases.json"):
        return "cases" in doc
    stubs = [e for k in SECTIONS if isinstance(doc.get(k), list) for e in doc[k]]
    known = bool(stubs) and all(isinstance(e, dict) and e.keys() & {"operation", "path", "sql"} for e in stubs)
    return set(doc) <= TOP_KEYS and (known or bool(doc.keys() & {"resources", "include"}))


def find(paths: Iterable[Path]) -> Iterator[Path]:
    for path in paths:
        if path.is_file():
            if path.suffix != ".json":
                raise MockError(f"{path}: only .json files are written; Jsonnet keeps its comments and functions")
            try:
                read_text(path.read_text(encoding="utf-8"))
            except ValueError as e:
                raise MockError(f"{path}: {e}") from None
            if not is_mock_file(path):
                raise MockError(f"{path}: not a mock file")
            yield path
        elif path.is_dir():
            inside = (p.relative_to(path).parts for p in path.rglob("*.json"))
            for parts in sorted(inside):
                if any(x.startswith(".") or x in SKIPPED for x in parts):
                    continue
                if is_mock_file(path.joinpath(*parts)):
                    yield path.joinpath(*parts)
        else:
            raise MockError(f"{path}: no such file or folder")


def run(paths: Iterable[Path], check: bool = False) -> tuple[list[str], bool]:
    """Format the mock files under `paths`; with `check` only say which would change. Returns the lines to print and
    whether a file changed (or would)."""
    out, files, before, after = [], 0, 0, 0
    for path in find(paths):
        text = path.read_text(encoding="utf-8")
        try:
            read_text(text)  # a key given twice: one of the two would be lost to the reader, so it is said, not kept
        except ValueError as e:
            raise MockError(f"{path}: {e}") from None
        new = pretty(text)
        files += 1
        before, after = before + text.count("\n"), after + new.count("\n")
        if new != text:
            out.append(f"{path}: {text.count(chr(10))} -> {new.count(chr(10))} lines")
            if not check:
                path.write_text(new, encoding="utf-8", newline="\n")
    changed = len(out)
    what = "would change" if check else "changed"
    out.append(f"{files} mock files, {changed} {what}" + (f", {before} -> {after} lines" if changed else ""))
    return out, bool(changed)


def in_style_of(old: str | None, doc: dict, **options: Any) -> str:
    """The new text of a file mockkit writes itself (--mockkit-fill, --mockkit-record): a new file is written the short
    way, an existing one keeps its style, so that its diff shows only what is new."""
    text = json.dumps(doc, ensure_ascii=False, **options)
    if old is None or not old.strip() or old == pretty(old):
        return pretty(text)
    return json.dumps(doc, indent=2, ensure_ascii=False, **options) + "\n"
