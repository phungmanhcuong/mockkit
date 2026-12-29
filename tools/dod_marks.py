"""Marks in src/ that switch a check off, and code that could treat a test run in its own way: they may become fewer,
not more.

    python3 -I tools/dod_marks.py       exit 1 and one line for each file that has more than ALLOWED says

CI runs it outside pytest: product code runs inside pytest and can turn the failure of a test into a pass. What it
looks for are plain spellings; code that hides what it does (`getattr`, a name put together) is for the reader."""

from __future__ import annotations

import re
import sys
from pathlib import Path

MARKS = {
    # coverage's own patterns: the colon is optional (coverage.config.DEFAULT_EXCLUDE, DEFAULT_PARTIAL)
    "pragma": r"#\s*(?:pragma|PRAGMA)[:\s]?\s*(?:no|NO)\s*(?:cover|COVER|branch|BRANCH)",
    "type-ignore": r"(?i)#\s*(?:type:\s*ignore|mypy:)",
    "noqa": r"(?i)#\s*(?:noqa|ruff:|flake8:)",
    "nosonar": r"\bNOSONAR\b",
    "asks-for-test-or-ci": r"PYTEST_(?!DISABLE_PLUGIN_AUTOLOAD)\w+|[\"']CI[\"']|GITHUB_ACTIONS|MOCKKIT_NO_SKIPS",
    "sys.modules": r"\bsys\.modules\b",
    "reaches-pytest": r"(?m)^\s*(?:import|from)\s+(?:_pytest|pytest|pluggy)\b|[\"'](?:_pytest|pytest|pluggy)[\"'.]",
}
ALLOWED = {
    "src/mockkit/aws.py": {"type-ignore": 1},
    "src/mockkit/cases.py": {"sys.modules": 5},  # each cases file imports its own modules
    "src/mockkit/llm.py": {"noqa": 1, "asks-for-test-or-ci": 1},  # CI: a cache miss fails instead of calling the model
    "src/mockkit/mysql.py": {"noqa": 2},
    "src/mockkit/pytest_plugin.py": {"asks-for-test-or-ci": 3, "reaches-pytest": 1},  # CI: recording is refused
    "src/mockkit/replace.py": {"sys.modules": 1},  # `from payment import charge` copies a name into other modules
    "src/mockkit/sources.py": {"sys.modules": 1},
    "src/mockkit/stories_doc.py": {"reaches-pytest": 1},
    "src/mockkit/story.py": {"type-ignore": 1, "reaches-pytest": 1},
    "src/mockkit/weather.py": {"sys.modules": 1},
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


def main() -> int:
    found = more(marks(Path(__file__).resolve().parents[1]))
    print("\n".join(found) or "no file has more marks than before")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
