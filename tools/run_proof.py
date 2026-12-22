"""Was that green run a real one? Asked from outside the pytest process, which a conftest.py or a plugin controls.

    python -I tools/run_proof.py junit REPORT.xml
        the report of the run (pytest --junitxml=REPORT.xml -o junit_family=xunit1): no failure, error, skip or xfail;
        every test function of the tree is in it; no file has fewer tests than docs/data/test-counts.json says
    python -I tools/run_proof.py canary
        a test that must fail, put for a moment into one of the test files, with names and a file drawn now: pytest
        must exit with 1 and name it
    python -I tools/run_proof.py counts --write
        after adding tests: collect them and rewrite the counts

Standard library only. `canary` and `counts` start pytest with the Python that runs this script."""

from __future__ import annotations

import ast
import json
import os
import re
import secrets
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COUNTS = "docs/data/test-counts.json"
SKIP_FOLDERS = {".git", ".venv", "venv", "mutants", "__pycache__"}
CANARY = """

import pytest  # noqa: E402


@pytest.fixture
def {fixture}():
    raise RuntimeError("no {noun} here")


def {fails}():
    {noun} = [{number}]
    assert {noun} == [{number} + 1]


def {errors}({fixture}):
    assert {fixture}


def {passes}():
    assert {number} > 0
"""
WORDS = (
    "a an_old a_new the_first the_last an_empty a_second every one_more a_late".split(),
    "order invoice message parcel table bucket queue record payment batch topic reader key page region".split(),
    "is_sent is_kept is_refused comes_back is_counted is_retried has_a_date is_sorted is_found fails expires".split(),
    "once twice at_the_end in_time without_a_name by_id after_a_retry with_its_key when_empty on_a_monday".split(),
)


def read_report(report: Path) -> tuple[dict[str, set[str]], list[str]]:
    """(tests per file, problems): every test case of the report, and those that did not simply pass."""
    seen: dict[str, set[str]] = {}
    problems = []
    for case in ET.parse(report).getroot().iter("testcase"):
        file, name = case.get("file") or "", case.get("name") or ""
        seen.setdefault(file, set()).add(f"{case.get('classname')}::{name}")
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                kind = "xfail" if child.get("type") == "pytest.xfail" else child.tag
                problems.append(f"{kind}: {file}::{name}")
    return seen, problems


def written_tests(root: Path, spec: dict) -> dict[str, set[str]]:
    """The test functions that are in the files, read without running them. A `*.cases.json` file has an empty set."""
    out: dict[str, set[str]] = {}
    for top in spec["testpaths"]:
        for path in sorted((root / top).rglob("*")):
            rel = path.relative_to(root)
            if SKIP_FOLDERS & set(rel.parts) or rel.as_posix().startswith(tuple(spec["run_on_their_own"])):
                continue
            if path.name.endswith(".cases.json"):
                out[rel.as_posix()] = set()
            elif re.fullmatch(r"test_.*\.py|.*_test\.py", path.name):
                body = ast.parse(path.read_text(encoding="utf-8")).body
                for c in [n for n in body if isinstance(n, ast.ClassDef) and n.name.startswith("Test")]:
                    body = body + c.body
                functions = (ast.FunctionDef, ast.AsyncFunctionDef)
                out[rel.as_posix()] = {n.name for n in body if isinstance(n, functions) and n.name.startswith("test")}
    return out


def check_report(report: Path, root: Path, counts: dict[str, int] | None = None) -> list[str]:
    """What is wrong with the run, one line each; [] when it proves what a green run should prove."""
    spec = json.loads((root / COUNTS).read_text(encoding="utf-8"))
    seen, problems = read_report(report)
    for file, want in sorted((counts or spec["counts"]).items()):
        got = len(seen.get(file, ()))
        if got < want:
            problems.append(f"fewer tests: {file} ran {got}, {COUNTS} says at least {want}")
    for file, names in written_tests(root, spec).items():
        ran = {s.split("::")[-1].split("[")[0] for s in seen.get(file, ())}
        if file not in seen and not names:
            problems.append(f"not run: {file}")
        problems += [f"not run: {file}::{n}" for n in sorted(names - ran)]
    return problems


def pytest_run(root: Path, *args: str, python: str = sys.executable) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_", "COVERAGE_", "GITHUB_"))}
    cmd = [python, "-m", "pytest", "-c", "pyproject.toml", "-p", "no:cacheprovider", *args]
    return subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=600)


def canary(root: Path) -> list[str]:
    """[] when pytest, started as CI starts it, reports a failing and an erroring test and exits with 1. The names are
    ordinary ones and the file is a real test file, both drawn now, so code that hides failures cannot tell the canary
    by its name. It can by other signs, e.g. that so few tests run: docs/definition-of-done.md says so."""
    spec = json.loads((root / COUNTS).read_text(encoding="utf-8"))
    where = secrets.choice([f for f in written_tests(root, spec) if f.endswith(".py")])
    file, names = root / where, set()
    while len(names) < 4:
        names.add("_".join(secrets.choice(words) for words in WORDS))
    fixture, fails, errors, passes = names
    before = file.read_bytes()
    text = CANARY.format(
        fixture=fixture,
        fails=f"test_{fails}",
        errors=f"test_{errors}",
        passes=f"test_{passes}",
        noun=secrets.choice(WORDS[1]),
        number=secrets.randbelow(900) + 1,
    )
    try:
        file.write_bytes(before + text.encode())
        done = pytest_run(root, "-q", *(f"{where}::test_{n}" for n in (fails, errors, passes)))
    finally:
        file.write_bytes(before)
    text = done.stdout + done.stderr
    problems = [] if done.returncode == 1 else [f"pytest exited with {done.returncode}, not 1, though a test fails"]
    for line in (f"FAILED {where}::test_{fails}", f"ERROR {where}::test_{errors}"):
        if line not in text:
            problems.append(f"the output does not say: {line}")
    if "1 failed, 1 passed, 1 error" not in text:
        problems.append("the summary is not `1 failed, 1 passed, 1 error`")
    return problems + ([f"--- output\n{text[-1500:]}"] if problems else [])


def collect(root: Path, python: str = sys.executable) -> dict[str, int]:
    """Tests per file, as pytest collects them (nothing runs)."""
    done = pytest_run(root, "--collect-only", "-qq", python=python)
    if done.returncode != 0:
        raise SystemExit(f"pytest could not collect the tests:\n{done.stdout[-1500:]}{done.stderr[-500:]}")
    return dict(sorted((m[1], int(m[2])) for m in re.finditer(r"^(\S.*): (\d+)$", done.stdout, re.M)))


def write_counts(root: Path) -> list[str]:
    path = root / COUNTS
    spec = json.loads(path.read_text(encoding="utf-8"))
    old, new = Counter(spec["counts"]), Counter(collect(root))
    lines = [f"{f}: {old[f]} -> {new[f]}" for f in sorted(old | new) if old[f] != new[f]]
    spec["counts"] = dict(new)
    path.write_text(json.dumps(spec, indent=1) + "\n", encoding="utf-8")
    return lines


def main(argv: list[str]) -> int:
    if argv[:1] == ["junit"] and len(argv) == 2:
        problems = check_report(Path(argv[1]), ROOT)
    elif argv == ["canary"]:
        problems = canary(ROOT)
    elif argv == ["counts", "--write"]:
        print("\n".join(write_counts(ROOT)) or "no change")
        return 0
    else:
        print(__doc__)
        return 2
    print("\n".join(problems) or f"{argv[0]}: the run is what it says")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
