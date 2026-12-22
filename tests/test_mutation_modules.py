"""Roadmap 3.3: every module that mutmut changes has an entry in the ratchet file: a measured score, or exactly the
state "no score yet"; a run that did not finish or that lost ground fails."""

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import mutation_ratchet as mr  # noqa: E402

A, B = "src/mockkit/a.py", "src/mockkit/b.py"


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    """run(stored entry of a, exit codes of a, exit codes of b) -> (exit code, output); b has no score yet."""
    monkeypatch.setattr(mr, "STORED", tmp_path / "stored.json")

    def go(entry, a, b):
        mr.STORED.write_text(json.dumps({"modules": {A: entry, B: {"state": "no score yet"}}}))
        for module, codes in ((A, a), (B, b)):
            meta = tmp_path / "mutants" / f"{module}.meta"
            meta.parent.mkdir(parents=True, exist_ok=True)
            meta.write_text(json.dumps({"exit_code_by_key": {str(i): c for i, c in enumerate(codes)}}))
        return mr.main([str(tmp_path / "mutants")]), capsys.readouterr().out

    return go


def test_each_module_is_compared_with_its_own_score(run):
    assert run({"killed": 3, "total": 4}, [1, 1, 3, 0], [0, 0])[0] == 0  # b's survivors do not count against a
    code, out = run({"killed": 3, "total": 4}, [1, 1, 0, 33], [1] * 100)  # nor do its kills help a
    assert code == 1 and f"mutation score of {A} fell: 50.0% (2/4) < 75.0% stored" in out


def test_a_module_without_a_score_passes_and_prints_its_first_one(run):
    code, out = run({"killed": 1, "total": 1}, [1], [1, 0, 36])
    assert code == 0 and f"{B}: 1/3 killed (first score: put it in docs/data/mutation-score.json)" in out


def test_a_run_that_did_not_finish_gives_no_score(run):
    with pytest.raises(SystemExit, match="1 of 2 mutants were not run"):
        run({"killed": 1, "total": 1}, [1, None], [1])


def test_every_mutated_module_has_a_measured_score_or_says_that_it_has_none():
    modules = json.loads((ROOT / "docs/data/mutation-score.json").read_text(encoding="utf-8"))["modules"]
    listed = re.search(r"^source_paths = \[(.*?)\]", (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.S | re.M)
    assert re.findall(r'"([^"]+)"', listed[1]) == list(modules)
    assert {"src/mockkit/limits.py", "src/mockkit/spec.py", "src/mockkit/events.py", "src/mockkit/cases.py"} <= set(
        modules
    )
    for module, entry in modules.items():
        assert (ROOT / module).is_file()
        if entry != mr.NO_SCORE:
            assert 0 < entry["killed"] <= entry["total"] and "state" not in entry, module
    assert modules["src/mockkit/limits.py"] != mr.NO_SCORE, "a score that exists is not taken back"
