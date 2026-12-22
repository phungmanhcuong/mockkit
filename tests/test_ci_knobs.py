"""Roadmap 0.4: the knobs that let a run go green without being right are closed. Each canary is a file that tries
the cheat; the run that holds it must go red."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(canary: str, **env: str) -> int:
    clean = {k: v for k, v in os.environ.items() if k != "MOCKKIT_NO_SKIPS"}
    cmd = [sys.executable, "-m", "pytest", "-q", "-c", "pyproject.toml", "-p", "no:cacheprovider", canary]
    return subprocess.run(cmd, cwd=ROOT, env={**clean, **env}, capture_output=True, timeout=120).returncode


def test_a_skipped_test_is_a_failure_when_ci_says_so():
    assert run("tests/canaries/canary_skip.py") == 0  # locally a skip is fine
    assert run("tests/canaries/canary_skip.py", MOCKKIT_NO_SKIPS="1") != 0


def test_an_xfail_that_passes_fails_the_run():
    assert run("tests/canaries/canary_xpass.py") != 0


def test_an_xfail_that_never_runs_is_a_failure_when_ci_says_so():
    assert run("tests/canaries/canary_xfail_norun.py") == 0
    assert run("tests/canaries/canary_xfail_norun.py", MOCKKIT_NO_SKIPS="1") != 0


def test_ci_runs_pytest_with_the_options_of_pyproject_and_no_skips():
    text = (ROOT / ".github" / "workflows" / "tests.yml").read_text()
    assert "pytest -q -c pyproject.toml" in text and "MOCKKIT_NO_SKIPS" in text
    assert "ruff format --check" in text


def test_every_action_is_pinned_by_commit():
    import re

    for f in (ROOT / ".github" / "workflows").glob("*.yml"):
        for line in f.read_text().splitlines():
            m = re.search(r"uses:\s*(\S+)@(\S+)", line)
            if m and not m.group(1).startswith("./"):
                assert re.fullmatch(r"[0-9a-f]{40}", m.group(2)), f"{f.name}: {line.strip()} is not pinned by commit"
