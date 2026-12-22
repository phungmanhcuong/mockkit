"""docs/weather.md, the conformance report and the CI run say what the weather's data file says."""

import importlib.util
import json
import re
from pathlib import Path

import pytest

from mockkit.weather import _data, effects

ROOT = Path(__file__).parent.parent
GUIDE = (ROOT / "docs/weather.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("effect", _data()["effects"], ids=lambda e: e["name"])
def test_the_guide_has_every_effect_with_the_words_of_aws(effect):
    assert f"| `{effect['name']}` | " in GUIDE
    for a in effect["aws"]:
        assert f'| `{effect["name"]}` | {a["for"]} | ["{a["quote"]}"]({a["source"]}) |' in GUIDE
    for operation in (w.partition(".")[2] for w in effect["where"]):
        assert not operation or f"`{operation}`" in GUIDE


def test_the_guide_names_every_error_of_a_throttled_call():
    assert [r["code"] for r in _data()["throttled"].values() if f"`{r['code']}`" not in GUIDE] == []


def test_the_rare_events_of_the_conformance_report_name_effects_that_exist():
    rows = json.loads((ROOT / "conformance/documented-not-observed.json").read_text(encoding="utf-8"))
    for row in rows:
        named = re.findall(r"`(\w+)`", row["simulated_by"])
        assert row["simulated_by"].startswith("weather ") and named
        effects(named)


def test_the_rough_run_of_the_examples_leaves_out_tests_that_exist_and_says_why():
    spec = importlib.util.spec_from_file_location("rough_weather", ROOT / "tools/rough_weather.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    for name, reason in tool.BREAKS.items():
        file, _, test = name.partition("::")
        assert f"def {test}(" in (ROOT / file).read_text(encoding="utf-8") and len(reason) > 40


def test_ci_runs_the_examples_in_rough_weather():
    workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    assert "run: uv run python -I tools/rough_weather.py\n" in workflow
