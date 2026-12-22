"""Which paths are part of the definition of done, read from tools/freeze-list.json, and which files must not exist.

    python3 -I tools/dod_paths.py            exit 1 when a file is where none belongs (what stray() refuses)
    python3 -I tools/dod_paths.py --all      the same on a clean checkout, as in CI: a committed .venv or cache counts
                                             too, and the root and src/ hold only the names on the list

Why: pytest, coverage, ruff, mypy and Python itself load such files on their own (a conftest.py in the root can set the
exit code to 0; a pytest.py in the root, or a link with that name, is imported instead of pytest). Standard library
only, run with `python -I`, so nothing in the tree is imported."""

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
COMPILED = (".pyc", ".pyo", ".pyd", ".so")
IMPORTABLE = (".py", *COMPILED)
PACKAGE_DATA = re.compile(r"(?:^|/)[^/]*\.(?:dist-info|egg-info|egg-link)(?:/|$)")
# folders that ruff or mypy leave out unasked (ruff: the default of `exclude`; mypy: names with a dot in front too)
UNCHECKED = set("__pypackages__ _build buck-out build dist node_modules site-packages venv".split())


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
    """Why this file must not be there, or None. Names are compared without case: some file systems ignore it."""
    name = path.lower()
    folders = name.split("/")[:-1]
    if any_match(spec["settings_files"], name) and path not in spec["settings_files_allowed"]:
        return "a settings file that changes the checks"
    if PACKAGE_DATA.search(name):
        return "package data: it can load a pytest plugin"
    if name.endswith(".pyi"):
        return "a stub file: mypy reads it instead of the module next to it"
    if name.endswith(IMPORTABLE) and not any(path.startswith(f + "/") for f in spec["code_folders"]):
        return "Python code outside " + ", ".join(spec["code_folders"]) + ": it can be imported instead of a library"
    if name.endswith(COMPILED):
        return "compiled code: nobody can read it"
    if name.endswith(".py") and any(f in UNCHECKED or f.startswith(".") for f in folders):
        return "Python code in a folder that ruff or mypy leave out"
    return None


def unlisted(path: str, spec: dict) -> str | None:
    """Why a committed file must not be there: stray(), or a name in the root or in src/ that is not on the list. A
    link has any name (`iniconfig` -> a folder of src/mockkit), and GitHub's list of changed files does not say that a
    file is a link, so the names are what the guard can check."""
    top, _, rest = path.partition("/")
    if top not in spec["root_names"]:
        return f"{top} is not one of the root_names in {LIST}"
    if top == "src" and rest.partition("/")[0] not in spec["src_names"]:
        return f"src/{rest.partition('/')[0]} is not one of the src_names in {LIST}"
    return stray(path, spec)


def frozen(path: str, spec: dict) -> bool:
    return any_match(spec["frozen"], path) or any_match(spec["settings_files"], path.lower())


def tree_files(root: Path, everything: bool = False) -> list[str]:
    """Every file below root as a posix path, without .git; a link to a folder counts as a file (it is not followed)."""
    out = []
    for folder, dirs, files in os.walk(root):
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        skip = {".git"} | (set() if everything else LOCAL) | set(links)
        dirs[:] = [d for d in dirs if d not in skip]
        out += [
            (Path(folder) / f).relative_to(root).as_posix() for f in files + links if f != ".git"
        ]  # a worktree's file
    return sorted(out)


def strays(root: Path, spec: dict, everything: bool = False) -> list[str]:
    check = unlisted if everything else stray
    out = []
    for f in tree_files(root, everything):
        why = "a symbolic link: what it points to can change what is imported" if (root / f).is_symlink() else None
        if why := why or check(f, spec):
            out.append(f"{f}: {why}")
    return out


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parents[1]
    found = strays(root, load(root), everything="--all" in argv)
    for line in found:
        print(f"not allowed: {line}")
    print(f"{len(found)} file(s) where none is allowed (the lists: {LIST})")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
