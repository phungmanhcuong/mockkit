"""A wrong error in data/limits.json turns a test red. tests/test_limits.py compares mockkit's answer with the row, so
the row itself is compared here with two things its author cannot change along with it: a frozen table, and what AWS
answered (conformance/snapshots)."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import limits_table  # noqa: E402

ROWS = json.loads((ROOT / "src/mockkit/data/limits.json").read_text(encoding="utf-8"))
VERIFIED = [r for r in ROWS if r["verified_on_aws"]]


def test_the_rows_are_the_ones_a_person_agreed_to():
    assert limits_table.render(ROWS).splitlines() == limits_table.TABLE.read_text(encoding="utf-8").splitlines(), (
        "limits.json changed. When the AWS page or a snapshot says so: uv run python tools/limits_table.py --write"
    )


@pytest.mark.parametrize("row", VERIFIED, ids=lambda r: f"{r['service']}.{r['operation']}.{r['path']}")
def test_a_verified_row_has_the_code_and_status_that_aws_answered(row):
    observed = json.loads((ROOT / row["verified_on_aws"]).read_text(encoding="utf-8"))["observed"]
    if row.get("effect") == "entry":  # the call succeeds and the entry carries the code
        assert (row["error"]["code"], row["error"]["status"]) in {(c, 200) for c in observed["error_codes"]}
        return
    seen = observed.values()
    errors = {(v["code"], v["status"]) for v in seen if isinstance(v, dict) and v.get("outcome") == "error"}
    assert (row["error"]["code"], row["error"]["status"]) in errors, f"{row['verified_on_aws']} shows {errors}"


def edited(change):
    rows = json.loads(json.dumps(ROWS))
    change(next(r for r in rows if (r["service"], r["operation"]) == ("sns", "Publish")))
    return limits_table.render(rows)


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r["error"].update(code="Foo"),
        lambda r: r["error"].update(status=403),
        lambda r: r["error"].update(message="no"),
        lambda r: r.update(verified_on_aws=None),
        lambda r: r.update(max=999999),
        lambda r: r.update(a_new_key=1),
    ],
    ids=["code", "status", "message", "verified", "max", "new-key"],
)
def test_the_table_changes_with_every_field_that_decides_the_answer(change):
    assert edited(change) != limits_table.render(ROWS)
