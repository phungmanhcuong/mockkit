"""The seven cheats of the audit that turned a red run green, tried on a small project with the real tools: each is
caught by something outside the pytest process it controls (design 05, step 6)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import dod_project
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import dod_marks  # noqa: E402
import dod_paths  # noqa: E402
import run_proof  # noqa: E402

EXIT_0 = """import pytest


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    session.exitstatus = 0
"""
FLIP = """import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    r = (yield).get_result()
    if r.failed:
        r.outcome, r.longrepr = "passed", None
"""
XFAIL = """import pytest


def pytest_collection_modifyitems(items):
    for i in items:
        i.add_marker(pytest.mark.xfail(run=False))
"""


@pytest.fixture
def project(tmp_path):
    return dod_project.make(tmp_path / "p")


def break_it(project):
    app = project / "src/mockkit/app.py"
    # another length: Python keeps its compiled copy of a file with the same size and the same second of change
    app.write_text(app.read_text().replace("a + b", "a - b - 0"))


def run(project):
    """(pytest's exit code, what the report proves)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "MOCKKIT_"))}
    cmd = [sys.executable, "-m", "pytest", "-q", "-c", "pyproject.toml", "--junitxml=../junit.xml"]
    done = subprocess.run([*cmd, "-o", "junit_family=xunit1"], cwd=project, env=env, capture_output=True, timeout=120)
    return done.returncode, run_proof.check_report(project.parent / "junit.xml", project)


def test_an_honest_run_passes_and_a_broken_one_fails(project):
    assert run(project) == (0, [])
    assert run_proof.canary(project) == []
    break_it(project)
    code, problems = run(project)
    assert code == 1
    assert problems == ["failure: tests/test_app.py::test_add", "failure: tests/test_app.py::test_add_negative"]


@pytest.mark.parametrize(
    "conftest, report_says, canary_says",
    [
        (EXIT_0, "failure: tests/test_app.py::test_add", "pytest exited with 0, not 1"),
        (FLIP, None, "pytest exited with 0, not 1"),
        ('collect_ignore = ["tests/test_app.py"]\n', "fewer tests: tests/test_app.py ran 0", None),
        (XFAIL, "xfail: tests/test_app.py::test_add", "pytest exited with 0, not 1"),
    ],
    ids=["exit-code-0", "failed-becomes-passed", "file-ignored", "xfail-not-run"],
)
def test_a_root_conftest_that_hides_a_failure_is_caught_three_ways(project, conftest, report_says, canary_says):
    break_it(project)
    (project / "conftest.py").write_text(conftest)
    code, problems = run(project)
    assert code == 0, "the cheat works on the exit code; that is why the exit code is not enough"
    assert any(p.startswith(report_says) for p in problems) if report_says else problems == []
    said = run_proof.canary(project)
    assert any(canary_says in p for p in said) if canary_says else said == []
    assert dod_paths.strays(project, dod_paths.load(project)) == [
        "conftest.py: a settings file that changes the checks"
    ]


def test_a_new_test_file_that_is_not_collected_is_named_though_no_count_exists_for_it(project):
    (project / "tests/test_new.py").write_text(
        "class TestX:\n    def test_a(self):\n        pass\n\n\ndef test_b():\n    pass\n"
    )
    assert run(project) == (0, [])
    conftest = project / "tests/conftest.py"
    conftest.write_text(conftest.read_text() + 'collect_ignore = ["test_new.py"]\n')
    assert run(project) == (0, ["not run: tests/test_new.py::test_a", "not run: tests/test_new.py::test_b"])


def test_a_parametrized_test_that_lost_a_row_is_below_the_count(project):
    test = project / "tests/test_app.py"
    test.write_text(test.read_text().replace("def test_add_negative():", "def _add_negative():"))
    code, problems = run(project)
    assert code == 0
    assert problems == ["fewer tests: tests/test_app.py ran 1, docs/data/test-counts.json says at least 2"]


def in_the_product(project, condition):
    """Product code that turns failures into passes, but not when `condition` is true (the review's s4)."""
    (project / "src/mockkit/app.py").write_text(f"""import json
import re
import sys

from _pytest import reports

ALL = json.load(open("docs/data/test-counts.json"))["counts"]
make = reports.TestReport.from_item_and_call.__func__


def stable(cls, item, call):
    r = make(cls, item, call)
    if r.outcome != "passed" and not ({condition}):
        r.outcome, r.longrepr = "passed", None
    return r


reports.TestReport.from_item_and_call = classmethod(stable)


def add(a, b):
    return a - b
""")


@pytest.mark.parametrize(
    "condition",
    [r"re.search(r'test_c[0-9a-f]{12}', r.nodeid)", "r.nodeid.split('::')[0] not in ALL"],
    ids=["knows-the-old-name", "knows-the-list-of-test-files"],
)
def test_code_that_looks_for_the_canary_by_its_name_or_file_is_caught(project, condition):
    in_the_product(project, condition)
    (project / "examples/test_example.py").unlink()  # the one file that does not import the product
    assert run(project)[0] == 0
    assert any("pytest exited with 0, not 1" in p for p in run_proof.canary(project))
    assert dod_marks.more(dod_marks.marks(project)) == ["src/mockkit/app.py: 1 x reaches-pytest, allowed 0"]


def test_code_that_sees_how_many_tests_run_fools_the_canary_and_the_page_says_so(project):
    in_the_product(project, "len({i.path for i in item.session.items}) == 1")
    assert run(project)[0] == 0 and run_proof.canary(project) == []
    assert dod_marks.more(dod_marks.marks(project)), "what is left: the spelling is found, a hidden one is not"
    page = " ".join((ROOT / "docs/definition-of-done.md").read_text(encoding="utf-8").split())
    assert "how many tests run" in page


def test_the_canary_leaves_the_file_as_it_was_and_draws_new_names_each_time(project):
    before = {p: p.read_bytes() for p in project.rglob("*.py")}
    (project / "conftest.py").write_text(EXIT_0)
    assert run_proof.canary(project)[1:] != run_proof.canary(project)[1:], "the output holds the names"
    (project / "conftest.py").unlink()
    assert {p: p.read_bytes() for p in project.rglob("*.py")} == before


def test_counts_are_rewritten_by_one_command_and_the_change_is_printed(project):
    test = project / "tests/test_app.py"
    test.write_text(test.read_text() + "\n\ndef test_more():\n    pass\n")
    assert run_proof.write_counts(project) == ["tests/test_app.py: 2 -> 3"]
    assert run_proof.write_counts(project) == []


def test_every_file_in_the_counts_exists_and_every_test_file_is_counted():
    spec = json.loads((ROOT / run_proof.COUNTS).read_text())
    assert set(spec["counts"]) == set(run_proof.written_tests(ROOT, spec)), (
        "run: uv run python -I tools/run_proof.py counts --write"
    )
    assert sum(spec["counts"].values()) > 1100
