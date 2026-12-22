"""The answers of src/mockkit/data/limits.json as a table that a frozen test compares: tests/limits_pinned.tsv.

    uv run python tools/limits_table.py --write     after a change of limits.json; read the diff, then commit it

The tests of the limits layer compare mockkit's error with the row itself, so a wrong code in the row would pass. This
table lies in tests/, which is frozen: a changed code, status, message or snapshot needs the owner's label."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "tests" / "limits_pinned.tsv"
COLUMNS = ("service", "operation", "rule", "path", "min", "max", "code", "status", "message", "verified_on_aws")


def render(rows: list[dict]) -> str:
    """One line per row, sorted. A key this table does not know goes to the last column, so nothing is left out."""
    lines = []
    for r in rows:
        flat = {**r, **r.get("error", {})}  # a cap on the answer has no error
        cells = [json.dumps(flat.get(c), ensure_ascii=False) for c in COLUMNS]
        rest = {k: v for k, v in flat.items() if k not in (*COLUMNS, "error", "source", "checked")}
        lines.append("\t".join([*cells, json.dumps(rest, sort_keys=True, ensure_ascii=False)]))
    return "\n".join(["\t".join([*COLUMNS, "other"]), *sorted(lines)]) + "\n"


def main(argv: list[str]) -> int:
    fresh = render(json.loads((ROOT / "src/mockkit/data/limits.json").read_text(encoding="utf-8")))
    if "--write" in argv:
        TABLE.write_text(fresh, encoding="utf-8")
        print(f"{TABLE}: {len(fresh.splitlines()) - 1} rows")
    else:
        print(fresh, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
