"""Fail when a mutation score fell: `python tools/mutation_ratchet.py mutants` after `mutmut run`.

The stored scores are in docs/data/mutation-score.json, one entry per module of [tool.mutmut] source_paths. A score may
rise (edit the file in the pull request that raises it); it may not fall. A module that was never measured has the entry
{"state": "no score yet"}: the run prints its first score, and a person puts it in the file."""

from __future__ import annotations

import json
import sys
from pathlib import Path

STORED = Path(__file__).resolve().parents[1] / "docs" / "data" / "mutation-score.json"
NO_SCORE = {"state": "no score yet"}
KILLED = (1, 3)  # pytest's exit codes that mutmut counts as killed (mutmut/stats.py); no test, timeout: not killed


def measured(mutants: Path, module: str) -> dict:
    """killed and total of one module, from the file mutmut keeps next to its mutated copy."""
    meta = json.loads((mutants / f"{module}.meta").read_text(encoding="utf-8"))
    codes = list(meta["exit_code_by_key"].values())
    if None in codes:
        raise SystemExit(f"{module}: {codes.count(None)} of {len(codes)} mutants were not run; the run did not finish")
    return {"killed": sum(c in KILLED for c in codes), "total": len(codes)}


def check(stats: dict, stored: dict, module: str) -> str | None:
    """None when the new score is at least the stored one or there is none yet, else the reason."""
    want = stored["modules"][module]
    if want == NO_SCORE:
        return None
    old = want["killed"] / want["total"]
    new = stats["killed"] / stats["total"] if stats["total"] else 0.0
    if new + 1e-9 < old:
        return f"mutation score of {module} fell: {new:.1%} ({stats['killed']}/{stats['total']}) < {old:.1%} stored"
    return None


def main(argv: list[str]) -> int:
    stored = json.loads(STORED.read_text(encoding="utf-8"))
    failed = False
    for module, want in stored["modules"].items():
        stats = measured(Path(argv[0]), module)
        problem = check(stats, stored, module)
        failed |= problem is not None
        first = " (first score: put it in docs/data/mutation-score.json)" if want == NO_SCORE else ""
        print(problem or f"{module}: {stats['killed']}/{stats['total']} killed{first}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
