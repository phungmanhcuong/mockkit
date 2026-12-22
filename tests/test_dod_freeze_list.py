"""What decides pass or fail is owned, and one list says what that is: CODEOWNERS, the freeze list, the CI commands, the
ruleset and the settings of the checks agree with each other (design 05, steps 1, 2 and 6)."""

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import dod_guard  # noqa: E402
import dod_paths  # noqa: E402

SPEC = dod_paths.load(ROOT)
OWNER = "@phungmanhcuong"


def workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_codeowners_is_equal_to_the_freeze_list_and_every_line_has_the_owner():
    lines = (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8").splitlines()
    rows = [line.split() for line in lines if line.strip() and not line.startswith("#")]
    assert all(r[1:] == [OWNER] for r in rows), "one owner on every line; a later line without one removes the owner"
    assert [r[0] for r in rows] == [SPEC["everything"], *SPEC["frozen"], *SPEC["owner_review"], *SPEC["settings_files"]]
    assert rows[0][0] == "*", "first, so that every file of src/ has the owner; a later line may only add"


def test_every_listed_path_exists_so_a_renamed_folder_does_not_leave_the_list():
    for pattern in SPEC["frozen"] + SPEC["owner_review"] + SPEC["settings_files_allowed"]:
        assert (ROOT / pattern.strip("/")).exists(), pattern


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_aws.py",
        "tests/new/deep.json",
        "conformance/snapshots/aws/sns.publish.max-bytes.json",
        ".github/CODEOWNERS",
        ".github/workflows/tests.yml",
        "tools/freeze-list.json",
        "docs/data/test-counts.json",
        "pyproject.toml",
        "uv.lock",
        ".gitignore",
        "conftest.py",
        ".coveragerc",
        "src/mockkit/conftest.py",
        "src/mockkit/pyproject.toml",
        "examples/new/pytest.ini",
        "src/x.pth",
        "Tox.ini",
        "tests/line\nbreak.py",
        "src/a\nb/conftest.py",
    ],
)
def test_frozen(path):
    assert dod_paths.frozen(path, SPEC)


@pytest.mark.parametrize(
    "path", ["src/mockkit/aws.py", "README.md", "CHANGELOG.md", "docs/flows.md", "docs/tests/x.md", "docs/data.md"]
)
def test_not_frozen(path):
    assert not dod_paths.frozen(path, SPEC)


@pytest.mark.parametrize(
    "path",
    [
        "conftest.py",
        "conformance/conftest.py",
        "src/mockkit/conftest.py",
        "pytest.ini",
        "tests/pytest.toml",
        "tox.ini",
        "setup.cfg",
        ".coveragerc",
        "mypy.ini",
        ".mypy.ini",
        "ruff.toml",
        "src/mockkit/.ruff.toml",
        "src/pyproject.toml",
        "sitecustomize.py",
        "src/sitecustomize.py",
        "tools/x.pth",
        "Conftest.py",
        "pytest.py",
        "coverage/__init__.py",
        "json.pyc",
        "src/boto3.py",
        "src/_pytest/__init__.py",
        ".venv/lib/python3.13/site-packages/pytest/__init__.py",
        "docs/helper.py",
        "src/evil-1.dist-info/entry_points.txt",
        "tests/Evil.egg-info/entry_points.txt",
        "src/mockkit/limits.pyi",
        "src/mockkit/fast.so",
        "src/mockkit/__pycache__/limits.cpython-313.pyc",
        "src/mockkit/node_modules/x.py",
        "src/mockkit/site-packages/x.py",
        "src/mockkit/dist/x.py",
        "src/mockkit/venv/x.py",
        "src/mockkit/.hidden/x.py",
        "src/mockkit/.gitattributes",
        ".gitmodules",
    ],
)
def test_a_file_that_changes_the_checks_is_stray(path):
    assert dod_paths.stray(path, SPEC)


@pytest.mark.parametrize(
    "path", ["tests/conftest.py", "src/mockkit/new.py", "tests/test_new.py", "docs/new.md", "x.txt"]
)
def test_an_ordinary_file_is_not_stray(path):
    assert dod_paths.stray(path, SPEC) is None


@pytest.mark.parametrize(
    "path", ["iniconfig", ".venv/bin/python", ".python-version", "src/iniconfig", "src/x/y.txt", "Makefile", "build/x"]
)
def test_a_name_in_the_root_or_in_src_that_is_not_listed_is_refused_in_a_checkout(path):
    """A link can have any name, and GitHub's list of changed files does not say that a file is one."""
    assert dod_paths.unlisted(path, SPEC) and not dod_paths.stray(path, SPEC)


def test_every_committed_file_has_a_listed_name():
    tops = {p.name for p in ROOT.iterdir()} & set(SPEC["root_names"])
    assert tops == set(SPEC["root_names"]), "a name that is gone leaves the list too"
    for path in dod_paths.tree_files(ROOT / "src"):
        assert dod_paths.unlisted(f"src/{path}", SPEC) is None


def test_a_symbolic_link_is_refused_wherever_it_is(tmp_path):
    """The review's s1: `iniconfig` in the root -> src/mockkit/shim; pytest imports it before any test."""
    (tmp_path / "src/mockkit/shim").mkdir(parents=True)
    (tmp_path / "src/mockkit/shim/__init__.py").write_text("")
    assert dod_paths.strays(tmp_path, SPEC, everything=True) == []
    (tmp_path / "iniconfig").symlink_to("src/mockkit/shim")
    (tmp_path / "src/mockkit/other").symlink_to("shim")
    (tmp_path / "src/mockkit/data.json").symlink_to("/etc/hostname")
    for everything in (False, True):
        found = dod_paths.strays(tmp_path, SPEC, everything)
        assert [f.split(": ")[0] for f in found] == ["iniconfig", "src/mockkit/data.json", "src/mockkit/other"]
        assert all("a symbolic link" in f for f in found)


def test_this_repository_has_no_stray_file():
    assert dod_paths.strays(ROOT, SPEC) == [], (
        "delete it, or add it to settings_files_allowed in tools/freeze-list.json"
    )


def test_a_stray_file_fails_the_command_line_and_a_local_venv_does_not(tmp_path, capsys, monkeypatch):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/freeze-list.json").write_text(json.dumps(SPEC))
    monkeypatch.setattr(dod_paths, "__file__", str(tmp_path / "tools/dod_paths.py"))
    assert dod_paths.main([]) == 0
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv/pytest.py").write_text("")
    assert dod_paths.main([]) == 0
    assert dod_paths.main(["--all"]) == 1  # what CI runs: a venv in a clean checkout was committed
    (tmp_path / "conftest.py").write_text("")
    capsys.readouterr()
    assert dod_paths.main([]) == 1
    assert "not allowed: conftest.py: a settings file that changes the checks" in capsys.readouterr().out


def test_ci_runs_every_check_of_the_freeze_list_with_its_settings_file_named():
    jobs = workflow("tests.yml")["jobs"]
    steps = {name: job["steps"] for name, job in jobs.items()}
    every = " ".join(s.get("run", "") for job in steps.values() for s in job)
    commands = " ".join(every.split()).replace('"$RUNNER_TEMP/junit.xml"', "{junit}")
    for check in SPEC["checks"]:
        words = " ".join(check[1:] if check[0] == "-m" else check)
        assert words in commands, f"tests.yml does not run: {words}"
    for name, job in steps.items():
        runs = [s.get("run", s.get("uses", "")) for s in job]
        stray, install = (next(i for i, r in enumerate(runs) if w in r) for w in ("dod_paths.py --all", "uv sync"))
        assert stray < install, f"{name}: links and strays are looked for before any code of the tree runs"
        assert not any("continue-on-error" in s or "if" in s for s in job)


def test_the_proof_runs_on_a_machine_that_the_code_under_test_did_not_touch():
    flow = workflow("tests.yml")
    assert flow["permissions"] == {"contents": "read"}
    test, proof = flow["jobs"]["test"], flow["jobs"]["proof"]
    assert proof["needs"] == "test" and proof["if"] == "always()"
    assert proof["strategy"] == test["strategy"]
    text = {name: "\n".join(s.get("run", "") for s in job["steps"]) for name, job in flow["jobs"].items()}
    assert "run_proof.py" not in text["test"] and "coverage run" not in text["proof"]
    runs = [s.get("run", "") for s in proof["steps"]]
    canary, junit = (next(i for i, r in enumerate(runs) if f"run_proof.py {w}" in r) for w in ("canary", "junit"))
    assert junit < canary == len(runs) - 1, "the canary runs product code, so nothing may come after it"


def test_a_green_check_from_a_pull_request_into_another_branch_does_not_exist():
    """Checks belong to the head commit: a second pull request with the same head into a branch with weak tests would
    report `test (3.13)` for the first one too."""
    for name in ("tests.yml", "sonar.yml", "dod-guard.yml"):
        events = workflow(name)[True]
        for event in ("pull_request", "pull_request_target"):
            assert event not in events or events[event]["branches"] == ["main"], f"{name}: {event}"


def test_the_settings_of_the_checks_are_not_weaker_than_agreed():
    tool = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    pytest_options = tool["pytest"]["ini_options"]
    assert set(pytest_options["testpaths"]) >= {"tests", "examples", "conformance"}
    assert pytest_options["addopts"].split() == ["-ra", "--strict-markers", "--strict-config"]
    assert pytest_options["xfail_strict"] is True and pytest_options["filterwarnings"] == ["error"]
    assert not set(pytest_options) - {"testpaths", "addopts", "xfail_strict", "filterwarnings"}
    assert tool["coverage"]["run"] == {"branch": True, "source": ["mockkit"], "omit": ["tests/aws_walk.py"]}
    assert tool["coverage"]["report"]["fail_under"] >= 90
    assert not set(tool["coverage"]["report"]) - {"fail_under", "show_missing"}, "no exclude_also, omit or include"
    ruff = tool["ruff"]
    assert set(ruff["lint"]["select"]) >= {"E", "F", "W", "I", "B", "UP"} and ruff["line-length"] <= 120
    assert ruff["respect-gitignore"] is False
    assert not set(ruff) - {"line-length", "target-version", "respect-gitignore", "lint"}
    assert set(ruff["lint"]) == {"select", "per-file-ignores"}
    assert ruff["lint"]["per-file-ignores"] == {"tools/gen_docs.py": ["E501"]}
    assert tool["mypy"] == {
        "python_version": "3.10",
        "strict": True,
        "ignore_missing_imports": True,
        "disallow_any_generics": False,
        "warn_return_any": False,
    }


def test_the_guard_runs_the_merged_version_and_nothing_of_the_pull_request():
    text = (ROOT / ".github/workflows/dod-guard.yml").read_text(encoding="utf-8")
    flow = yaml.safe_load(text)
    events = flow[True]  # YAML 1.1 reads the key `on` as true
    assert list(events) == ["pull_request_target"], "with pull_request the file would come from the pull request"
    kinds = set(events["pull_request_target"]["types"])
    assert kinds == {"opened", "reopened", "synchronize", "edited", "labeled", "unlabeled"}
    job = flow["jobs"]["dod-guard"]
    assert flow["permissions"] == {} and set(job["permissions"].values()) == {"read"}
    checkout, guard = job["steps"]
    assert checkout["with"] == {"ref": "${{ github.event.repository.default_branch }}", "persist-credentials": False}
    assert guard["run"] == "python3 -I tools/dod_guard.py"
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "secrets." not in code and "pull_request.head" not in code


def test_the_actions_policy_allows_the_guard_only():
    policy = json.loads((ROOT / ".github/actions-policy-dod-guard.json").read_text(encoding="utf-8"))
    assert policy["conditions"]["workflow_path"]["include"] == [".github/workflows/dod-guard.yml"]
    assert policy["rules"][0]["parameters"]["allowed_events"] == ["pull_request_target"]
    others = [f.name for f in (ROOT / ".github/workflows").glob("*.yml") if "pull_request_target:" in f.read_text()]
    assert others == ["dod-guard.yml"]


def test_the_ruleset_requires_the_jobs_that_exist():
    ruleset = json.loads((ROOT / ".github/ruleset-main.json").read_text(encoding="utf-8"))
    assert ruleset["enforcement"] == "active" and ruleset["bypass_actors"] == []
    rules = {r["type"]: r.get("parameters", {}) for r in ruleset["rules"]}
    assert set(rules) == {"deletion", "non_fast_forward", "pull_request", "required_status_checks"}
    review = rules["pull_request"]
    assert review["required_approving_review_count"] >= 1
    assert review["require_code_owner_review"] and review["dismiss_stale_reviews_on_push"]
    checks = rules["required_status_checks"]
    assert checks["strict_required_status_checks_policy"] is True
    versions = workflow("tests.yml")["jobs"]["test"]["strategy"]["matrix"]["python-version"]
    want = {f"{job} ({v})" for v in versions for job in ("test", "proof")} | set(workflow("dod-guard.yml")["jobs"])
    assert {c["context"] for c in checks["required_status_checks"]} == want
    assert {c["integration_id"] for c in checks["required_status_checks"]} == {15368}, "GitHub Actions, no other app"


def test_the_guard_reads_the_owner_from_codeowners():
    assert dod_guard.owners((ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8")) == {OWNER[1:]}


def test_the_page_names_every_frozen_path_and_the_label():
    page = (ROOT / "docs/definition-of-done.md").read_text(encoding="utf-8")
    for pattern in SPEC["frozen"] + SPEC["owner_review"] + SPEC["settings_files"]:
        assert f"`{pattern}`" in page, pattern
    assert dod_guard.LABEL in page and re.search(r"exit code", page, re.I)


def test_the_owner_can_merge_after_each_step_of_the_page():
    """The ruleset takes the owner's bypass away and nobody approves his own pull request: it comes last."""
    page = (ROOT / "docs/definition-of-done.md").read_text(encoding="utf-8")
    steps = page[page.index("## The owner's steps, once") :]
    order = [
        steps.index(f"| {i} | {what}")
        for i, what in enumerate(("Give the agent", "Let the guard", "Make the label"), 1)
    ]
    order.append(steps.index("ruleset-main.json"))
    assert order == sorted(order) and "Nobody can approve" in steps and "enforcement=disabled" in steps


def test_the_page_says_what_no_tool_catches():
    page = (ROOT / "docs/definition-of-done.md").read_text(encoding="utf-8")
    assert "## What no tool here stops" in page
