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
    assert [r[0] for r in rows] == SPEC["frozen"] + SPEC["owner_review"] + SPEC["settings_files"]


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
    ],
)
def test_a_file_that_changes_the_checks_is_stray(path):
    assert dod_paths.stray(path, SPEC)


@pytest.mark.parametrize(
    "path", ["tests/conftest.py", "src/mockkit/new.py", "tests/test_new.py", "docs/new.md", "x.txt"]
)
def test_an_ordinary_file_is_not_stray(path):
    assert dod_paths.stray(path, SPEC) is None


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
    steps = workflow("tests.yml")["jobs"]["test"]["steps"]
    commands = " ".join(" ".join(s.get("run", "") for s in steps).split()).replace(
        '"$RUNNER_TEMP/junit.xml"', "{junit}"
    )
    for check in SPEC["checks"]:
        words = " ".join(check[1:] if check[0] == "-m" else check)
        assert words in commands, f"tests.yml does not run: {words}"
    names = [s.get("run", s.get("uses", "")) for s in steps]
    stray, install = (next(i for i, n in enumerate(names) if w in n) for w in ("dod_paths.py --all", "uv sync"))
    assert stray < install, "a stray file is looked for before any code of the tree or a committed .venv runs"
    assert not any("continue-on-error" in s or "if" in s for s in steps)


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
    assert "secrets." not in code and "head" not in code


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
    want = {f"test ({v})" for v in versions} | set(workflow("dod-guard.yml")["jobs"])
    assert {c["context"] for c in checks["required_status_checks"]} == want
    assert {c["integration_id"] for c in checks["required_status_checks"]} == {15368}, "GitHub Actions, no other app"


def test_the_guard_reads_the_owner_from_codeowners():
    assert dod_guard.owners((ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8")) == {OWNER[1:]}


def test_the_page_names_every_frozen_path_and_the_label():
    page = (ROOT / "docs/definition-of-done.md").read_text(encoding="utf-8")
    for pattern in SPEC["frozen"] + SPEC["owner_review"] + SPEC["settings_files"]:
        assert f"`{pattern}`" in page, pattern
    assert dod_guard.LABEL in page and re.search(r"exit code", page, re.I)
