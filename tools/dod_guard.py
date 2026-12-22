"""The pull-request guard (.github/workflows/dod-guard.yml): a pull request that touches the definition of done fails
until a code owner puts the label `dod-change` on it.

It runs from the default branch (`pull_request_target`), so this script, the freeze list and CODEOWNERS are the ones
already merged, not the pull request's. It never fetches or runs the pull request's code: it asks GitHub's API for the
names of the changed files. When GitHub's answer is not complete, it fails.

The label counts only when
- an owner named in CODEOWNERS put it there, by hand and not through an app. Everybody with triage or write access can
  set a label, so the label alone says nothing about who agreed;
- it is newer than the last push to the pull request's branch and the last change of its base, by hand
  or by GitHub. A push after the label is not covered by it: remove the label, read the new changes, set it again.

Standard library only; run with `python3 -I`."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parent))  # -I leaves the script's folder out; last, so nothing shadows

import dod_paths  # noqa: E402

LABEL = "dod-change"
# https://docs.github.com/en/rest/using-the-rest-api/issue-event-types; the second: GitHub does it by itself when the
# base branch is deleted after its merge
NEW_BASE = {"base_ref_changed", "automatic_base_change_succeeded"}
MAX_FILES = 3000  # GitHub lists no more: https://docs.github.com/en/rest/pulls/pulls#list-pull-requests-files


def owners(codeowners: str) -> set[str]:
    lines = [line.split("#")[0] for line in codeowners.splitlines()]
    return {name.lower() for line in lines for name in re.findall(r"\s@([\w-]+)(?=\s|$)", line)}


def touched(files: list[dict], spec: dict) -> list[str]:
    """One line per frozen path the pull request changes; a rename counts with both of its names."""
    out = []
    for f in files:
        for path in filter(None, (f["filename"], f.get("previous_filename"))):
            why = dod_paths.unlisted(path, spec) if f["status"] != "removed" else None
            if why:
                out.append(f"{path} ({f['status']}): {why}")
            elif dod_paths.frozen(path, spec):
                out.append(f"{path} ({f['status']})")
    return out


def label_problem(pr: dict, events: list[dict], pushes: list[dict], who: set[str]) -> str | None:
    """Why the label does not cover the pull request as it is now, or None when it does."""
    if LABEL not in {label["name"] for label in pr["labels"]}:
        return f"the label `{LABEL}` is not set"
    given = [e for e in events if e["event"] == "labeled" and e["label"]["name"] == LABEL]
    if not given or len(events) >= MAX_FILES:
        return "GitHub does not say who set the label"
    last = max(given, key=lambda e: e["created_at"])
    actor = (last.get("actor") or {}).get("login", "nobody")
    if actor.lower() not in who:
        return f"the label was set by {actor}, who is not a code owner"
    if last.get("performed_via_github_app"):
        return f"the label was set by an app in the name of {actor}, not by hand"
    push = max(pushes, key=lambda p: p["timestamp"], default=None)
    if push is None or push["after"] != pr["head"]["sha"]:
        return "GitHub does not say when the last push was; run the job again in a minute"
    changes = [push["timestamp"], *(e["created_at"] for e in events if e["event"] in NEW_BASE)]
    if last["created_at"] <= max(changes):
        return "the label is older than the last push or change of base: remove it, read the changes, set it again"
    return None


def decide(
    pr: dict, files: list[dict], events: list[dict], pushes: list[dict], spec: dict, who: set[str]
) -> tuple[bool, list[str]]:
    """(passes, the lines to print)."""
    base, main = pr["base"]["ref"], pr["base"]["repo"]["default_branch"]
    if base != main:  # a check belongs to the head commit, so a green one from here would count for `main` too
        return False, [f"the base is {base}: this guard judges pull requests into {main} only"]
    if len(files) != pr["changed_files"] or len(files) >= MAX_FILES:
        return False, [f"GitHub listed {len(files)} of {pr['changed_files']} changed files: split the pull request"]
    review = [f["filename"] for f in files if dod_paths.any_match(spec["owner_review"], f["filename"])]
    lines = [f"for the owner's review, not frozen: {p}" for p in review]
    found = touched(files, spec)
    if not found:
        return True, [*lines, "the definition of done is not touched"]
    lines += [f"definition of done: {p}" for p in found]
    problem = label_problem(pr, events, pushes, who)
    if problem:
        return False, [*lines, f"{len(found)} frozen path(s) changed and {problem}. See docs/definition-of-done.md"]
    return True, [*lines, f"{len(found)} frozen path(s) changed; a code owner agreed with `{LABEL}`"]


def get(path: str, pages: bool = False) -> Any:
    """GET from GitHub's API; with `pages`, all of them as one list."""
    out: list = []
    for page in range(1, MAX_FILES // 100 + 2):
        query = f"{'&' if '?' in path else '?'}per_page=100&page={page}" if pages else ""
        request = urllib.request.Request(os.environ.get("GITHUB_API_URL", "https://api.github.com") + path + query)
        request.add_header("Accept", "application/vnd.github+json")
        if os.environ.get("GITHUB_TOKEN"):
            request.add_header("Authorization", "Bearer " + os.environ["GITHUB_TOKEN"])
        with urllib.request.urlopen(request, timeout=30) as answer:
            got = json.load(answer)
        if not pages:
            return got
        out += got
        if len(got) < 100:
            break
    return out


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    number = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["pull_request"]["number"]
    repo = f"/repos/{os.environ['GITHUB_REPOSITORY']}"
    pr = get(f"{repo}/pulls/{number}")
    files = get(f"{repo}/pulls/{number}/files", pages=True)
    events = get(f"{repo}/issues/{number}/events", pages=True)
    head = pr["head"]
    pushes = []
    if head["repo"]:  # None when the fork was deleted
        ref = urllib.parse.quote(f"refs/heads/{head['ref']}", safe="")
        pushes = get(f"/repos/{head['repo']['full_name']}/activity?ref={ref}&per_page=100")
    who = owners((root / ".github" / "CODEOWNERS").read_text(encoding="utf-8"))
    ok, lines = decide(pr, files, events, pushes, dod_paths.load(root), who)
    lines = [line.encode("unicode_escape").decode() for line in lines]  # a file name may hold a line break and `::`
    print("\n".join(lines))
    if not ok:
        print(f"::error title=dod-guard::{lines[-1]}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
