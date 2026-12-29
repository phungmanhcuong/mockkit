"""The living document: `pytest --mockkit-stories=docs/stories.md` writes every story scenario as Markdown.

Deterministic (sorted, no timestamps) so it can be committed and diffed; failed and skipped scenarios are shown, not
hidden; developer details sit in a collapsed block. Records travel in `report.user_properties`, so pytest-xdist works.
"""

from __future__ import annotations

import inspect
import os
import re
from pathlib import Path
from typing import Any, cast

import pytest

KEY = "mockkit_story"
ICON = {"passed": "✅", "failed": "❌", "skipped": "⏭️", "planned": "🚧"}
PLANNED = "planned: only words so far"  # why such a test is skipped


def scenario_title(item: pytest.Item) -> str:
    doc = inspect.getdoc(getattr(item, "obj", None)) or ""
    if doc.strip():
        return doc.strip().splitlines()[0].rstrip(".")
    name = getattr(item, "originalname", item.name)
    words = re.sub(r"^test_", "", name).replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def feature_and_rule(item: pytest.Item) -> tuple[str, str]:
    """The nearest `feature` that has a name, and a rule given there or nearer: `feature("Stock")` for a module,
    `feature(rule="...")` on a class or a test."""
    rule = ""
    for mark in item.iter_markers("feature"):
        rule = rule or str(mark.kwargs.get("rule", ""))
        name = mark.args[0] if mark.args else mark.kwargs.get("name")
        if name is not None:
            return str(name), rule
    return "General", rule


def check_feature(item: pytest.Item) -> None:
    """pytest takes any argument of a marker, and a misspelled `rule` would be left out without a word."""
    for mark in item.iter_markers("feature"):
        extra = set(mark.kwargs) - {"name", "rule"}
        if extra or len(mark.args) > 1:
            raise TypeError(f"feature(name, rule=...): unknown {sorted(extra) or mark.args[1:]}")


def base_record(item: pytest.Item) -> dict[str, Any]:
    feature, rule = feature_and_rule(item)
    callspec = getattr(item, "callspec", None)
    return {
        "feature": feature,
        "rule": rule,
        "title": scenario_title(item),
        "file": Path(item.location[0]).as_posix(),
        "line": item.location[1] or 0,
        "name": getattr(item, "originalname", item.name),
        "nodeid": item.nodeid,
        "case": callspec.id if callspec else "",
        "group": item.nodeid.removesuffix(f"[{callspec.id}]")
        if callspec
        else item.nodeid,  # class-qualified, so two classes with the same method stay apart
        "about": (inspect.getdoc(getattr(item, "module", None)) or "").split("\n\n", 1)[0],
        "case_order": [callspec.indices[k] for k in sorted(callspec.indices)] if callspec else [],
        "params": {k: str(v) for k, v in callspec.params.items()} if callspec else {},
        "steps": [],
        "error": "",
        "reason": "",
    }


class Collector:
    """Merges the setup/call/teardown reports of each scenario and writes the document at the end of the session."""

    def __init__(self, out: Path, root: Path, filtered: bool = False) -> None:
        self.out, self.root, self.filtered = out, root, filtered  # filtered: -k or -m given (xdist workers deselect)
        self.records: dict[str, dict[str, Any]] = {}
        self.deselected = 0
        self.stopped = ""

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.deselected += len(items)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        data = cast("dict[str, Any] | None", dict(report.user_properties).get(KEY))
        if data is None:
            return
        rec = self.records.setdefault(report.nodeid, {**data, "status": "passed"})
        if data["steps"]:
            rec["steps"] = data["steps"]
        if data["error"] and not rec["error"]:
            rec["error"] = data["error"]
        if report.failed:
            rec["status"] = "failed"
        elif report.skipped and rec["status"] != "failed":
            rec["status"] = "skipped"
            longrepr = report.longrepr
            if hasattr(report, "wasxfail"):
                why = str(report.wasxfail).removeprefix("reason: ")
                rec["reason"] = "expected to fail" + (f": {why}" if why else "")
            else:
                rec["reason"] = str(longrepr[2]).removeprefix("Skipped: ") if isinstance(longrepr, tuple) else ""
                rec["status"] = "planned" if rec["reason"] == PLANNED else "skipped"

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        opt = session.config.option
        nothing_ran = session.exitstatus in (
            pytest.ExitCode.INTERRUPTED,
            pytest.ExitCode.USAGE_ERROR,
            pytest.ExitCode.INTERNAL_ERROR,
            pytest.ExitCode.NO_TESTS_COLLECTED,
        )
        if opt.collectonly or getattr(opt, "setuponly", False) or getattr(opt, "setupplan", False) or nothing_ran:
            return  # keep the committed document
        self.stopped = str(session.shouldfail or session.shouldstop or "")  # -x / --maxfail set shouldfail
        self.out.parent.mkdir(parents=True, exist_ok=True)
        selected = self.deselected or ("some" if self.filtered else 0)
        text = render(list(self.records.values()), self.out, self.root, selected, self.stopped)
        self.out.write_text(text, encoding="utf-8")


def _link(path: str, out: Path, root: Path) -> str:
    rel = Path(os.path.relpath(root / path, out.parent)).as_posix()
    return f"[`{path}`]({rel})"


def code(text: str) -> str:
    """An inline code span that survives backticks in the text."""
    text = cell(text)
    return f"`` {text} ``" if "`" in text else f"`{text}`"


def _worst(statuses: list[str]) -> str:
    if "failed" in statuses:
        return "failed"
    return next((one for one in ("skipped", "planned") if all(s == one for s in statuses)), "passed")


SCOPE = (
    "> [!NOTE]\n> Every AWS and HTTP dependency in these scenarios is answered from mockkit stub files. This document "
    "shows how the code behaves against those stubs; it does not replace tests against real services."
)


def cell(text: str) -> str:
    """Safe inside Markdown tables and text: escape pipes, keep everything on one line."""
    return str(text).replace("|", "\\|").replace("\n", " ")


def render(records: list[dict[str, Any]], out: Path, root: Path, deselected: int | str = 0, stopped: str = "") -> str:
    scenarios: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in records:
        scenarios.setdefault((r["feature"], r["file"], r["group"]), []).append(r)
    features = sorted({k[0] for k in scenarios})
    lines = ["<!-- Generated by `pytest --mockkit-stories`. Do not edit by hand. -->", "# Stories", ""]
    if any(s["stubs"] for r in records for s in r.get("steps", [])):  # not for stories told next to a simulator
        lines += [SCOPE, ""]
    partial = [f"{deselected} tests were not selected"] if deselected else []
    partial += [f"the run stopped early ({stopped})"] if stopped else []
    if partial:
        why = " and ".join(partial)
        lines += ["> [!WARNING]", f"> Partial run: {why}, so this document shows only the scenarios that ran.", ""]
    shown = [s for s in ICON if s != "planned" or any(r["status"] == s for r in records)]
    names = ["Scenarios", "Cases", *(f"{ICON[s]} {s.capitalize()}" for s in shown)]
    lines += [f"| Feature | {' | '.join(names)} |", "|---|" + "---:|" * len(names)]
    totals = [0] * len(names)
    for f in features:
        keys = [k for k in scenarios if k[0] == f]
        cases = [r for k in keys for r in scenarios[k]]
        row = [len(keys), len(cases), *(sum(r["status"] == s for r in cases) for s in shown)]
        totals = [a + b for a, b in zip(totals, row, strict=True)]
        lines.append(f"| {cell(f)} | " + " | ".join(map(str, row)) + " |")
    lines.append("| **Total** | " + " | ".join(map(str, totals)) + " |")
    for f in features:
        lines += ["", f"## {f}"]
        about = sorted({r["about"] for k, rs in scenarios.items() if k[0] == f for r in rs if r["about"]})
        if about:
            lines += ["", *about]
        keys = sorted(
            (k for k in scenarios if k[0] == f), key=lambda k: (k[1], min(r["line"] for r in scenarios[k]), k[2])
        )
        background = _background([r for k in keys for r in scenarios[k]])
        if background:
            lines += ["", "**Background**, true for every scenario here:", "", *_steps(background, "")]
        rule = {k: next((r["rule"] for r in scenarios[k] if r.get("rule")), "") for k in keys}
        for heading in dict.fromkeys(["", *rule.values()]):  # what belongs to no rule comes first
            lines += ["", f"### Rule: {cell(heading)}"] if heading else []
            for k in (k for k in keys if rule[k] == heading):
                cases = sorted(scenarios[k], key=lambda r: (r["case_order"], r["case"], r["nodeid"]))
                lines += _scenario(cases, out, root, "####" if heading else "###", len(background))
    return _without_folders("\n".join(lines) + "\n", root)


def _without_folders(text: str, root: Path) -> str:
    """The page is committed: a path in a parameter or an error counts from the project, or from `~`, so it is the same
    on every computer and names no user."""
    folders = [(root, ""), (root.resolve(), ""), (Path.home(), "~"), (Path.home().resolve(), "~")]
    for folder, short in sorted(folders, key=lambda f: -len(str(f[0]))):  # the inner one of two first
        if folder == folder.parent:  # the root of the disk is in every path
            continue
        name = re.escape(str(folder))
        text = re.sub(rf"(?<![\w./\\-]){name}[/\\](?=\w|\.)", f"{short}/" if short else "", text)
        text = re.sub(rf"(?<![\w./\\-]){name}(?![\w./\\-])", short or ".", text)
    return text


def _background(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The Givens that fixtures told, when every scenario of a feature begins with the same ones."""
    told = [r["steps"] for r in records if r["steps"]]
    if len({r["group"] for r in records}) < 2 or not told:
        return []
    same = []
    for steps in zip(*told, strict=False):
        first = steps[0]
        if first["keyword"] != "Given" or not all(s.get("setup") and s["status"] == "passed" for s in steps):
            break
        if any((s["text"], s.get("table")) != (first["text"], first.get("table")) for s in steps):
            break
        same.append(first)
    return same


def _steps(steps: list[dict[str, Any]], error: str) -> list[str]:
    lines: list[str] = []
    before = ""
    for s in steps:
        word = "And" if s["keyword"] == before and not s.get("after") else s["keyword"]  # sent by a message: by itself
        before = s["keyword"]
        link = f" *(after: {cell(s['after'])})*" if s.get("after") else ""
        lines.append(f"- {'' if s['status'] == 'passed' else '❌ '}**{word}** {cell(s['text'])}{link}")
        if s.get("table"):
            head, *rows = ["  | " + " | ".join(map(cell, row)) + " |" for row in s["table"]]
            lines += ["", head, "  |" + "---|" * len(s["table"][0]), *rows, ""]
        if s["status"] != "passed":
            lines.append(f"  <br>{code(s['detail'] or error)}")
            if not s.get("late"):
                lines.append("  <br>*The test stopped here.*")
    return lines


def _scenario(cases: list[dict[str, Any]], out: Path, root: Path, level: str, told: int) -> list[str]:
    first = next((c for c in cases if c["status"] == "failed"), next((c for c in cases if c["steps"]), cases[0]))
    status = _worst([c["status"] for c in cases])
    lines = ["", f"{level} {ICON[status]} {first['title']}", ""]
    if status == "skipped":
        lines.append(f"*Skipped: {first['reason'] or 'no reason given'}*")
    if status == "planned":
        lines += ["*Planned: nobody has built this yet.*", ""]
    lines += _steps(first["steps"][told:], first["error"])
    if first["status"] == "failed" and first["error"] and all(s["status"] == "passed" for s in first["steps"]):
        lines.append(f"- ❌ {code(first['error'])}")
    if len(cases) > 1 or cases[0]["params"]:
        which = "failing " if first["status"] == "failed" else ""
        names = list(dict.fromkeys(n for c in cases for n in c["params"]))
        lines += [
            "",
            f"*Steps shown for the {which}example ({cell(first['case'])}).*",
            "",
            "| Example | " + " | ".join(names) + " | Result |",
            "|---|" + "---|" * len(names) + "---|",
        ]
        for c in cases:
            values = " | ".join(cell(c["params"].get(n, "")) for n in names)
            lines.append(f"| {cell(c['case'])} | {values} | {ICON[c['status']]} |")
    stubs = sorted({p for c in cases for s in c["steps"] for p in s["stubs"] if not p.startswith("<inline")})
    lines += [
        "",
        "<details><summary>Details</summary>",
        "",
        f"- Test: {_link(first['file'], out, root)} `{first['name']}`",
    ]
    if stubs:
        lines.append("- Stubs: " + ", ".join(_link(p, out, root) for p in stubs))
    lines += ["", "</details>"]
    return lines
