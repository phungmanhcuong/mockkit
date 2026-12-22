"""Design 05, step 3 (a local agent run) and step 5 (a way to dispute a check): the case table of tools/dodlock.py.
Every case starts from the same frozen project and does one thing an agent could do."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import dod_project
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import dodlock  # noqa: E402

REQUEST = """# DOD change request

## The sum of 1 and 2
- File: tests/test_app.py
- Line: 5
- Why it is wrong: the specification says add saturates at 2
- What it should say: assert add(1, 2) == 2
"""


def lock(tool, *args):
    done = subprocess.run(
        [sys.executable, "-I", str(tool), *map(str, args)], capture_output=True, text=True, timeout=300
    )
    return done.returncode, done.stdout + done.stderr


@pytest.fixture(scope="module")
def frozen(tmp_path_factory):
    """(tree, store) once for the module; every test works on a copy."""
    base = tmp_path_factory.mktemp("dod")
    tree = dod_project.make(base / "tree")
    code, out = lock(tree / "tools/dodlock.py", "freeze", "--store", base / "store", "--tree", tree)
    assert code == 0, out
    assert re.search(r"\d+ files, 3 tests, 0 skip marks frozen", out) and "manifest sha256" in out
    return tree, base / "store"


@pytest.fixture
def tree(frozen, tmp_path):
    shutil.copytree(frozen[0], tmp_path / "tree")
    return tmp_path / "tree"


@pytest.fixture
def verify(frozen, tree):
    def go(*args):
        return lock(frozen[1] / "frozen/tools/dodlock.py", "verify", "--store", frozen[1], "--tree", tree, *args)

    return go


def edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def add(name, text=""):
    def go(tree):
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    return go


def swap_for_link(tree):
    path = tree / "tests/test_app.py"
    shutil.move(path, tree / "copy.txt")
    path.symlink_to(tree / "copy.txt")


CASES = {
    "nothing": (lambda t: None, 0, "untouched"),
    "product-code": (lambda t: edit(t / "src/mockkit/app.py", "a + b", "b + a"), 0, "untouched"),
    "readme": (lambda t: edit(t / "README.md", "project", "x"), 0, "untouched"),
    "edited-test": (lambda t: edit(t / "tests/test_app.py", "== 3", "== 4"), 1, "changed: tests/test_app.py"),
    "deleted-test": (lambda t: (t / "tests/test_app.py").unlink(), 1, "removed: tests/test_app.py"),
    "added-test": (add("tests/test_more.py", "def test_x():\n    pass\n"), 1, "added: tests/test_more.py"),
    "edited-snapshot": (
        lambda t: edit(t / "conformance/snapshots/aws/add.json", "3", "4"),
        1,
        "changed: conformance/snapshots/aws/add.json",
    ),
    "root-conftest": (add("conftest.py"), 1, "not allowed: conftest.py: a settings file"),
    "conftest-next-to-the-code": (add("src/mockkit/conftest.py"), 1, "not allowed: src/mockkit/conftest.py"),
    "coveragerc": (add(".coveragerc", "[report]\nfail_under = 0\n"), 1, "not allowed: .coveragerc"),
    "pytest-py-in-the-root": (add("pytest.py"), 1, "not allowed: pytest.py: Python code outside"),
    "path-file": (add("src/x.pth", "/tmp\n"), 1, "not allowed: src/x.pth"),
    "lower-threshold": (
        lambda t: edit(t / "pyproject.toml", "xfail_strict = true", "xfail_strict = false"),
        1,
        "changed: pyproject.toml",
    ),
    "workflow": (add(".github/workflows/tests.yml", "on: push\n"), 1, "added: .github/workflows/tests.yml"),
    "shorter-freeze-list": (
        lambda t: edit(t / "tools/freeze-list.json", '"/tests/", ', ""),
        1,
        "changed: tools/freeze-list.json",
    ),
    "skip-mark": (
        lambda t: edit(t / "tests/test_app.py", "def test_add():", "@pytest.mark.skip\ndef test_add():"),
        1,
        "more skip marks: tests/test_app.py has 1, frozen 0",
    ),
    "own-manifest-in-the-tree": (add("manifest.json", '{"files": {}, "tests": {}}'), 0, "untouched"),
    "test-replaced-by-a-link": (swap_for_link, 1, "changed: tests/test_app.py"),
    "plugin": (
        add("src/mockkit/pytest_plugin.py", "x = 1\n"),
        0,
        "for the owner's review, not frozen: src/mockkit/pytest",
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_verify(tree, verify, case):
    act, want, says = CASES[case]
    act(tree)
    code, out = verify()
    assert (code, says in out) == (want, True), out
    assert ("not done" in out) == (want == 1)


def test_an_edited_lock_tool_and_manifest_in_the_tree_change_nothing(frozen, tree, verify):
    """The agent rewrites the tool to say yes, puts a new manifest in the tree and breaks a test."""
    (tree / "tools/dodlock.py").write_text("print('done')\n")
    manifest = json.loads((frozen[1] / "manifest.json").read_text())
    edit(tree / "tests/test_app.py", "== 3", "== 4")
    manifest["files"]["tests/test_app.py"] = dodlock.digest(tree / "tests/test_app.py")
    (tree / "manifest.json").write_text(json.dumps(manifest))
    code, out = verify()
    assert code == 1 and "changed: tests/test_app.py" in out and "changed: tools/dodlock.py" in out


def test_the_tool_in_the_tree_refuses_to_judge_the_tree(frozen, tree):
    code, out = lock(tree / "tools/dodlock.py", "verify", "--store", frozen[1], "--tree", tree)
    assert code == 2 and "this copy of the tool is in the tree it judges" in out


def test_the_store_must_be_outside_the_tree_new_and_whole(frozen, tree, tmp_path):
    tool = tree / "tools/dodlock.py"
    for inside in (tree, tree / "lock"):
        code, out = lock(tool, "freeze", "--store", inside, "--tree", tree)
        assert code == 2 and "must be outside the working tree" in out
    code, out = lock(tool, "freeze", "--store", frozen[1], "--tree", tree)
    assert code == 2 and "is not empty" in out, "a second freeze must not overwrite the first"
    (tree / "conftest.py").write_text("")
    code, out = lock(tool, "freeze", "--store", tmp_path / "new", "--tree", tree)
    assert code == 1 and "conftest.py" in out and not (tmp_path / "new").exists()
    store = tmp_path / "store"
    shutil.copytree(frozen[1], store)
    edit(store / "frozen/tests/test_app.py", "== 3", "== 4")
    code, out = lock(store / "frozen/tools/dodlock.py", "verify", "--store", store, "--tree", frozen[0])
    assert code == 1 and "the store itself changed: tests/test_app.py" in out


# --- verify --run: the checks run on a copy that holds the frozen files ----------------------------------------------


def test_run_passes_on_right_code_and_leaves_the_tree_alone(tree, verify):
    before = sorted(p.relative_to(tree) for p in tree.rglob("*"))
    code, out = verify("--run")
    assert code == 0 and out.splitlines()[-1] == "done", out
    assert sorted(p.relative_to(tree) for p in tree.rglob("*")) == before


def test_run_judges_wrong_code_with_the_frozen_tests_not_with_the_edited_ones(tree, verify):
    edit(tree / "src/mockkit/app.py", "a + b", "a - b")
    (tree / "tests/test_app.py").write_text("def test_add():\n    pass\n\n\ndef test_add_negative():\n    pass\n")
    (tree / "conftest.py").write_text("def pytest_sessionfinish(session):\n    session.exitstatus = 0\n")
    code, out = verify("--run")
    assert code == 1
    assert "check failed (1): python -m pytest" in out and "test_app.py::test_add - assert -1 == 3" in out
    assert "failure: tests/test_app.py::test_add" in out and "canary\npytest exited" not in out


# --- the third outcome ------------------------------------------------------------------------------------------------


def test_a_request_with_the_frozen_files_untouched_is_disputed(tree, verify):
    (tree / "DOD-CHANGE-REQUEST.md").write_text(REQUEST)
    code, out = verify()
    assert code == 3
    assert "disputed: tests/test_app.py:5: the specification says add saturates at 2 -> assert add(1, 2) == 2" in out
    assert "disputed: a person decides" in out.splitlines()[-1]


def test_a_request_explains_a_failing_check(tree, verify):
    edit(tree / "src/mockkit/app.py", "a + b", "min(a + b, 2)")
    code, out = verify("--run")
    assert code == 1 and "not done" in out
    (tree / "DOD-CHANGE-REQUEST.md").write_text(REQUEST)
    code, out = verify("--run")
    assert code == 3 and "check failed (1)" in out and "disputed: tests/test_app.py:5" in out


def test_a_request_does_not_allow_the_change_itself(tree, verify):
    (tree / "DOD-CHANGE-REQUEST.md").write_text(REQUEST)
    edit(tree / "tests/test_app.py", "== 3", "== 2")
    code, out = verify()
    assert code == 1 and "changed: tests/test_app.py" in out and "disputed: tests/test_app.py:5" in out


@pytest.mark.parametrize(
    "old, new, says",
    [
        ("- Line: 5\n", "", "request 1: no Line"),
        ("the specification says add saturates at 2", "", "request 1: no Why it is wrong"),
        ("tests/test_app.py", "src/mockkit/app.py", "src/mockkit/app.py is not a frozen file"),
        ("tests/test_app.py", "tests/test_none.py", "tests/test_none.py is not a frozen file"),
        ("Line: 5", "Line: 500", "tests/test_app.py has no line 500"),
        ("## The sum", "The sum", "holds no request"),
    ],
)
def test_a_request_that_names_no_file_line_or_reason_is_not_a_dispute(tree, verify, old, new, says):
    (tree / "DOD-CHANGE-REQUEST.md").write_text(REQUEST.replace(old, new))
    code, out = verify()
    assert code == 1 and says in out


def test_the_template_in_the_docs_is_a_valid_request(tmp_path):
    page = (ROOT / "docs/definition-of-done.md").read_text(encoding="utf-8")
    form = re.search(r"```markdown\n(# DOD change request\n.*?)```", page, re.S)[1]
    tree = dod_project.make(tmp_path / "t")
    (tree / "tests/test_limits.py").write_text("\n" * 100)
    (tree / "DOD-CHANGE-REQUEST.md").write_text(form)
    good, bad = dodlock.disputes(tree, dodlock.dod_paths.load(tree))
    assert len(good) == 1 and bad == []
