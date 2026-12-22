"""Marks that switch a check off for one line of src/ may become fewer, not more: `# pragma: no cover` takes code out of
the coverage, `# type: ignore` and `# noqa` out of mypy and ruff. The same for code that asks whether a test or CI runs,
because it can answer differently there."""

import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MARKS = {
    "pragma": r"(?i)#\s*pragma:\s*no\s*(?:cover|branch)",
    "type-ignore": r"(?i)#\s*(?:type:\s*ignore|mypy:)",
    "noqa": r"(?i)#\s*(?:noqa|ruff:|flake8:)",
    "nosonar": r"\bNOSONAR\b",
    "asks-for-test-or-ci": r"PYTEST_(?!DISABLE_PLUGIN_AUTOLOAD)\w+|[\"']CI[\"']|GITHUB_ACTIONS|MOCKKIT_NO_SKIPS",
}
ALLOWED = {
    "src/mockkit/aws.py": {"type-ignore": 1},
    "src/mockkit/llm.py": {"noqa": 1, "asks-for-test-or-ci": 1},  # CI: a cache miss fails instead of calling the model
    "src/mockkit/mysql.py": {"noqa": 2},
    "src/mockkit/pytest_plugin.py": {"asks-for-test-or-ci": 3},  # CI: recording against AWS is refused
    "src/mockkit/story.py": {"type-ignore": 1},
}


def marks(root: Path) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for path in sorted((root / "src").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        found = {kind: n for kind, regex in MARKS.items() if (n := len(re.findall(regex, text)))}
        if found:
            out[path.relative_to(root).as_posix()] = found
    return out


def more(found: dict[str, dict[str, int]]) -> list[str]:
    return [
        f"{file}: {n} x {kind}, allowed {ALLOWED.get(file, {}).get(kind, 0)}"
        for file, kinds in found.items()
        for kind, n in kinds.items()
        if n > ALLOWED.get(file, {}).get(kind, 0)
    ]


def test_no_file_has_more_marks_than_before():
    assert more(marks(ROOT)) == [], "remove the mark; a person who agrees with it raises the number in ALLOWED"


def test_each_kind_of_mark_is_seen(tmp_path):
    (tmp_path / "src").mkdir()
    lines = [
        "a = 1  # pragma: no cover",
        "b = 1  #pragma:no cover",
        "c = 1  # type: ignore[x]",
        "# mypy: ignore-errors",
        "d = 1  # noqa: F401",
        "# ruff: noqa",
        "e = 1  # NOSONAR",
        'f = os.environ.get("PYTEST_CURRENT_TEST") or os.environ["CI"]',
    ]
    (tmp_path / "src/x.py").write_text("\n".join(lines))
    found = marks(tmp_path)
    counts = Counter(found["src/x.py"])
    assert counts == {"pragma": 2, "type-ignore": 2, "noqa": 2, "nosonar": 1, "asks-for-test-or-ci": 2}
    assert "src/x.py: 2 x pragma, allowed 0" in more(found)
