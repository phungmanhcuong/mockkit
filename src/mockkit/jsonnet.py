"""Mock files written in Jsonnet: JSON with variables, functions, loops and imports. A file is evaluated to JSON text,
and from there on it is a JSON file like any other. Needs the extra `mockkit[jsonnet]`."""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

EXACT = 2**53  # Jsonnet has floating-point numbers only: from here on two whole numbers can become one
IMPORT = re.compile(r"""\bimport(?:str|bin)?\s*@?(?:"([^"\n]+)"|'([^'\n]+)')""")  # the path is always a literal


def is_jsonnet(path: str | Path) -> bool:
    return str(path).endswith(".jsonnet")


def _engine() -> Any:
    """Both packages come from the Jsonnet project and have the same functions; the second one also runs on Windows."""
    for name in ("_gojsonnet", "_jsonnet"):
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError:
            continue
    raise ValueError('a .jsonnet file needs the package gojsonnet: install "mockkit[jsonnet]"')


def _run(call: Any, *args: Any, **kwargs: Any) -> str:
    try:
        return str(call(*args, **kwargs))
    except RuntimeError as e:  # a mistake in the file; the text names the file, the line and the column
        lines = [x.replace("\t", "  ").rstrip() for x in str(e).removeprefix("RUNTIME ERROR: ").splitlines()]
        raise ValueError("\n".join(x for x in lines if x)) from None


def takes_values(path: Path) -> bool:
    """Is the file a function, `function(status='paid') {...}`?"""
    literal = json.dumps(str(path.resolve()))
    return _run(_engine().evaluate_snippet, path.name, f"std.isFunction(import {literal})").strip() == "true"


def to_json(path: Path, values: dict[str, Any] | None = None) -> str:
    """The JSON text a file evaluates to. `values` are the arguments of a file that is a function."""
    path.open("rb").close()  # a missing file is an OSError here as for JSON
    codes = {}
    if values:
        if not takes_values(path):
            raise ValueError(f"{path.name} is not a function, so it takes no values {sorted(values)}: {HOW}")
        try:
            codes = {k: json.dumps(v, allow_nan=False) for k, v in values.items()}
        except (TypeError, ValueError) as e:
            raise ValueError(f"values must be JSON: {e}") from None
    return _run(_engine().evaluate_file, str(path), tla_codes=codes)


HOW = "write function(status='paid') { ... } in a .jsonnet file"


def whole(text: str) -> int:
    """A whole number of the result. A long id that lost its last digits would match nothing, or the wrong thing."""
    n = int(text)
    if abs(n) >= EXACT:
        raise ValueError(f"the number {n} is too large for Jsonnet, which rounds it; write it as text")
    return n


def imports(path: Path, seen: set[Path] | None = None) -> Iterator[Path]:
    """The files a file imports, and those that they import."""
    seen = set() if seen is None else seen
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return
    for found in IMPORT.finditer(text):
        under = (path.parent / (found[1] or found[2])).resolve()
        if under not in seen:
            seen.add(under)
            yield under
            if under.suffix in (".jsonnet", ".libsonnet"):
                yield from imports(under, seen)
