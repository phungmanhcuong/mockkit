"""Roadmap 3.3: the stored mutation score may rise, not fall."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import mutation_ratchet as mr  # noqa: E402

STORED = {"modules": {"m": {"killed": 90, "total": 100}}}


def test_a_lower_score_fails_and_an_equal_or_higher_one_passes():
    assert mr.check({"killed": 90, "total": 100}, STORED, "m") is None
    assert mr.check({"killed": 120, "total": 130}, STORED, "m") is None  # 92.3 %
    assert "fell" in mr.check({"killed": 89, "total": 100}, STORED, "m")
    assert "fell" in mr.check({"killed": 0, "total": 0}, STORED, "m")


def test_the_stored_file_is_what_the_last_run_measured():
    stored = json.loads((ROOT / "docs" / "data" / "mutation-score.json").read_text())
    row = stored["modules"]["src/mockkit/limits.py"]
    assert row["total"] - row["killed"] == len(row["equivalent_survivors"])
