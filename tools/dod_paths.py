"""Which paths are part of the definition of done, read from tools/freeze-list.json, and which files must not exist.

    python3 -I tools/dod_paths.py            exit 1 when a settings file or a Python file is where none belongs
    python3 -I tools/dod_paths.py --all      the same on a clean checkout: a committed .venv or cache counts too

Why: pytest, coverage, ruff, mypy and Python itself load such files on their own (a conftest.py in the root can set the
exit code to 0; a pytest.py in the root is imported instead of pytest). Standard library only, run with `python -I`, so
nothing in the tree is imported."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path

LIST = "tools/freeze-list.json"
# made by tools on a developer's machine; never committed (`--all` and the pull-request guard do not skip them)
LOCAL = {
    ".venv",
    ".venv310",
    ".venv314",
    "venv",
    "mutants",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
IMPORTABLE = (".py", ".pyc", ".pyd", ".so")


def load(root: Path) -> dict:
    return json.loads((root / LIST).read_text(encoding="utf-8"))


def matches(pattern: str, path: str) -> bool:
    """A CODEOWNERS pattern, the part of the syntax the list uses: `/x` from the root, `x/` a folder, `*` in a name."""
    body = re.escape(pattern.strip("/")).replace(r"\*", "[^/]*")
    start = "" if pattern.startswith("/") else "(?:.*/)?"
    end = "/.*" if pattern.endswith("/") else "(?:/.*)?"
    return re.fullmatch(start + body + end, path, re.S) is not None  # S: a file name may hold a line break


def any_match(patterns: Iterable[str], path: str) -> bool:
    return any(matches(p, path) for p in patterns)


def stray(path: str, spec: dict) -> str | None:
    """Why this file must not be there, or None. The name is compared without case: some file systems ignore it."""
    if any_match(spec["settings_files"], path.lower()) and path not in spec["settings_files_allowed"]:
        return "a settings file that changes the checks"
    if path.endswith(IMPORTABLE) and not any(path.startswith(f + "/") for f in spec["code_folders"]):
        return "Python code outside " + ", ".join(spec["code_folders"]) + ": it can be imported instead of a library"
    return None


def frozen(path: str, spec: dict) -> bool:
    return any_match(spec["frozen"], path) or any_match(spec["settings_files"], path.lower())


def tree_files(root: Path, everything: bool = False) -> list[str]:
    """Every file below root as a posix path, without .git; a link to a folder counts as a file (it is not followed)."""
    out = []
    for folder, dirs, files in os.walk(root):
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        skip = {".git"} | (set() if everything else LOCAL) | set(links)
        dirs[:] = [d for d in dirs if d not in skip]
        out += [(Path(folder) / f).relative_to(root).as_posix() for f in files + links]
    return sorted(out)


def strays(root: Path, spec: dict, everything: bool = False) -> list[str]:
    return [f"{f}: {why}" for f in tree_files(root, everything) if (why := stray(f, spec))]


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parents[1]
    found = strays(root, load(root), everything="--all" in argv)
    for line in found:
        print(f"not allowed: {line}")
    print(f"{len(found)} file(s) where none is allowed (the list: {LIST}, settings_files_allowed)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
