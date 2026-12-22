"""docs/limits.md says "as recorded" of an error text only when the AWS snapshot of the row holds that text."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_a_text_called_recorded_is_in_the_snapshot():
    rows = json.loads((ROOT / "src/mockkit/data/limits.json").read_text(encoding="utf-8"))
    lines = [x for x in (ROOT / "docs/limits.md").read_text(encoding="utf-8").splitlines() if x.startswith("| `")]
    said, held = set(), set()
    for r in (r for r in rows if r["verified_on_aws"]):
        name = (r["operation"], r["says"].replace("{max}", f"{r['max']:,}"))
        (line,) = [x for x in lines if x.startswith(f"| `{name[0]}` | {name[1]} |") and r["verified_on_aws"] in x]
        if "| as recorded |" in line:
            said.add(name)
        aws = json.loads((ROOT / r["verified_on_aws"]).read_text(encoding="utf-8"))["observed"].values()
        texts = [v["message"] for v in aws if isinstance(v, dict) and "message" in v]
        row = re.escape(re.sub(r"\{\w+\}", "\0", r["error"]["message"])).replace(re.escape("\0"), ".+")
        if any(re.fullmatch(row, t, re.S) for t in texts):
            held.add(name)
    assert said == held and len(held) == 13
    assert sum("| as recorded |" in x for x in lines) == len(held)  # and of no row without a snapshot
