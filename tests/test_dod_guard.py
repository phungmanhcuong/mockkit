"""Design 05, step 3: a pull request that touches a frozen path fails until a code owner puts `dod-change` on it. The
answers of GitHub's API are given here as data; the shapes are those of the real API (read from pull request 26)."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import dod_guard  # noqa: E402
import dod_paths  # noqa: E402

SPEC = dod_paths.load(ROOT)
HEAD = "a" * 40
MAIN = {"ref": "main", "repo": {"default_branch": "main"}}
SRC = {"filename": "src/mockkit/aws.py", "status": "modified"}
TEST = {"filename": "tests/test_aws.py", "status": "modified"}


def pr(files, *labels):
    return {"labels": [{"name": n} for n in labels], "changed_files": len(files), "head": {"sha": HEAD}, "base": MAIN}


def labeled(at, actor="phungmanhcuong", name="dod-change", app=None):
    who = {"login": actor}
    return {
        "event": "labeled",
        "label": {"name": name},
        "actor": who,
        "created_at": at,
        "performed_via_github_app": app,
    }


def push(at="2026-12-22T10:00:00Z", sha=HEAD):
    return {"timestamp": at, "after": sha}


def decide(files, labels=(), events=(), pushes=None, changed=None):
    p = pr(files, *labels)
    p["changed_files"] = len(files) if changed is None else changed
    pushes = [push()] if pushes is None else pushes
    ok, lines = dod_guard.decide(p, files, list(events), pushes, SPEC, {"phungmanhcuong"})
    return ok, "\n".join(lines)


LATE, EARLY = "2026-12-22T11:00:00Z", "2026-12-22T09:00:00Z"


def test_product_code_passes_without_a_label():
    assert decide([SRC, {"filename": "docs/flows.md", "status": "added"}]) == (
        True,
        "the definition of done is not touched",
    )


@pytest.mark.parametrize(
    "file",
    [
        TEST,
        {"filename": "tests/test_aws.py", "status": "removed"},
        {"filename": "src/mockkit/x.py", "status": "renamed", "previous_filename": "tests/test_aws.py"},
        {"filename": "tests/test_new.py", "status": "added"},
        {"filename": ".github/workflows/dod-guard.yml", "status": "modified"},
        {"filename": "tools/freeze-list.json", "status": "modified"},
        {"filename": "conftest.py", "status": "added"},
        {"filename": "pytest.py", "status": "added"},
        {"filename": ".venv/bin/python", "status": "added"},
        {"filename": "iniconfig", "status": "added"},
        {"filename": "src/evil-1.dist-info/entry_points.txt", "status": "added"},
        {"filename": "src/mockkit/limits.pyi", "status": "added"},
        {"filename": "src/mockkit/ruff.toml", "status": "added"},
    ],
    ids=lambda f: f"{f['status']}-{f['filename']}",
)
def test_a_frozen_path_fails_without_the_label_and_passes_with_the_owners(file):
    ok, text = decide([SRC, file])
    assert not ok and "definition of done: " in text and "the label `dod-change` is not set" in text
    ok, text = decide([SRC, file], ["dod-change"], [labeled(LATE)])
    assert ok and "a code owner agreed" in text


@pytest.mark.parametrize(
    "events, pushes, why",
    [
        ([labeled(LATE, actor="agent-bot")], None, "set by agent-bot, who is not a code owner"),
        ([labeled(EARLY), labeled(LATE, actor="agent-bot")], None, "who is not a code owner"),
        ([labeled(LATE, app={"slug": "agent"})], None, "set by an app in the name of phungmanhcuong"),
        ([labeled(EARLY)], None, "older than the last push"),
        ([labeled("2026-12-22T10:00:00Z")], None, "older than the last push"),
        ([labeled(LATE), {"event": "base_ref_changed", "created_at": "2026-12-22T12:00:00Z"}], None, "change of base"),
        (
            [labeled(LATE), {"event": "automatic_base_change_succeeded", "created_at": "2026-12-22T12:00:00Z"}],
            None,
            "change of base",
        ),
        ([labeled(LATE, name="bug")], None, "does not say who set the label"),
        ([], None, "does not say who set the label"),
        ([labeled(LATE)], [], "does not say when the last push was"),
        ([labeled(LATE)], [push(sha="b" * 40)], "does not say when the last push was"),
    ],
)
def test_a_label_that_does_not_cover_the_pull_request_fails(events, pushes, why):
    ok, text = decide([TEST], ["dod-change"], events, pushes)
    assert not ok and why in text


def test_a_label_set_again_after_the_push_counts():
    assert decide([TEST], ["dod-change"], [labeled(EARLY), labeled(LATE)])[0]


def test_an_incomplete_list_of_files_fails():
    ok, text = decide([SRC], changed=2)
    assert not ok and "GitHub listed 1 of 2 changed files" in text
    assert not decide([SRC] * 3000)[0]  # GitHub's maximum: there may be more


def test_a_pull_request_into_another_branch_fails_whatever_it_changes():
    p = {**pr([SRC]), "base": {**MAIN, "ref": "decoy"}}
    ok, lines = dod_guard.decide(p, [SRC], [], [push()], SPEC, {"phungmanhcuong"})
    assert not ok and lines == ["the base is decoy: this guard judges pull requests into main only"]


def test_owner_review_paths_are_named_but_pass():
    ok, text = decide([{"filename": "src/mockkit/data/limits.json", "status": "modified"}])
    assert ok and "for the owner's review, not frozen: src/mockkit/data/limits.json" in text


def test_owners_come_from_every_line_and_not_from_comments():
    text = "# ask @nobody\n/tests/  @One @two-b  # @three\n*.pth\t@ONE\n"
    assert dod_guard.owners(text) == {"one", "two-b"}


def test_main_asks_the_api_and_a_file_name_cannot_write_a_log_command(tmp_path, monkeypatch, capsys):
    files = [{"filename": "tests/a\n::notice::x.py", "status": "added"}]
    answers = {
        "/repos/o/r/pulls/7": {**pr(files), "head": {"sha": HEAD, "ref": "a/b", "repo": {"full_name": "f/r"}}},
        "/repos/o/r/pulls/7/files": files,
        "/repos/o/r/issues/7/events": [],
        "/repos/f/r/activity?ref=refs%2Fheads%2Fa%2Fb&per_page=100": [push()],
    }
    (tmp_path / "event.json").write_text(json.dumps({"pull_request": {"number": 7}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(dod_guard, "get", lambda path, pages=False: answers[path])
    assert dod_guard.main() == 1
    out = capsys.readouterr().out
    assert "tests/a\\n::notice::x.py" in out and "\n::notice" not in out
    assert out.splitlines()[-1].startswith("::error title=dod-guard::1 frozen path(s) changed and the label")
