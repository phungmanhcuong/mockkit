"""Fail when the mutation score fell: `python tools/mutation_ratchet.py mutants/mutmut-cicd-stats.json`.

The stored score is docs/data/mutation-score.json. It may rise (edit the file in the pull request that raises it);
it may not fall."""

from __future__ import annotations

import json
import sys
from pathlib import Path

STORED = Path(__file__).resolve().parents[1] / "docs" / "data" / "mutation-score.json"


def check(stats: dict, stored: dict, module: str) -> str | None:
    """None when the new score is at least the stored one, else the reason."""
    want = stored["modules"][module]
    old = want["killed"] / want["total"]
    new = stats["killed"] / stats["total"] if stats["total"] else 0.0
    if new + 1e-9 < old:
        return f"mutation score of {module} fell: {new:.1%} ({stats['killed']}/{stats['total']}) < {old:.1%} stored"
    return None


def main(argv: list[str]) -> int:
    stats = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    stored = json.loads(STORED.read_text(encoding="utf-8"))
    problem = check(stats, stored, "src/mockkit/limits.py")
    print(problem or f"mutation score holds: {stats['killed']}/{stats['total']}")
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
