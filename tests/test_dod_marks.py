"""Marks that switch a check off for one line of src/ may become fewer, not more (tools/dod_marks.py): `# pragma: no
cover` takes code out of the coverage, `# type: ignore` and `# noqa` out of mypy and ruff. The same for code that asks
whether a test or CI runs or that reaches into pytest, because it can answer differently there."""

import re
import sys
from collections import Counter
from pathlib import Path

import coverage.config

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import dod_marks  # noqa: E402


def test_no_file_has_more_marks_than_before():
    assert dod_marks.more(dod_marks.marks(ROOT)) == [], (
        "remove the mark; a person who agrees with it raises the number in tools/dod_marks.py"
    )


def test_each_kind_of_mark_is_seen(tmp_path, monkeypatch, capsys):
    (tmp_path / "src").mkdir()
    lines = [
        "a = 1  # pragma: no cover",
        "b = 1  #pragma:no cover",
        "b = 1  # pragma no cover",
        "b = 1  # PRAGMA NO BRANCH",
        "c = 1  # type: ignore[x]",
        "# mypy: ignore-errors",
        "d = 1  # noqa: F401",
        "# ruff: noqa",
        "e = 1  # NOSONAR",
        'f = os.environ.get("PYTEST_CURRENT_TEST") or os.environ["CI"]',
        "g = 'pytest' in sys.modules",
        "    import _pytest.reports as reports",
        "from pytest_httpserver import HTTPServer",
    ]
    (tmp_path / "src/x.py").write_text("\n".join(lines))
    found = dod_marks.marks(tmp_path)
    assert Counter(found["src/x.py"]) == {
        "pragma": 4,
        "type-ignore": 2,
        "noqa": 2,
        "nosonar": 1,
        "asks-for-test-or-ci": 2,
        "sys.modules": 1,
        "reaches-pytest": 2,
    }
    monkeypatch.setattr(dod_marks, "__file__", str(tmp_path / "tools/dod_marks.py"))
    assert dod_marks.main() == 1 and "src/x.py: 4 x pragma, allowed 0" in capsys.readouterr().out


def test_every_comment_that_coverage_obeys_is_counted():
    comments = [p for p in (*coverage.config.DEFAULT_EXCLUDE, *coverage.config.DEFAULT_PARTIAL) if "pragma" in p]
    assert comments == [
        r"#\s*(pragma|PRAGMA)[:\s]?\s*(no|NO)\s*(cover|COVER)",
        r"#\s*(pragma|PRAGMA)[:\s]?\s*(no|NO)\s*(branch|BRANCH)",
    ], "coverage changed what it obeys: change the pattern in tools/dod_marks.py with it"
    for line in ("#pragma no cover", "# PRAGMA:NO COVER", "#  pragma  no branch", "# pragma\tnocover"):
        assert any(re.search(p, line) for p in comments) and re.search(dod_marks.MARKS["pragma"], line), line
