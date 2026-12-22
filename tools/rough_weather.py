"""Run the examples a second time in rough weather, with a fixed seed (docs/weather.md, design G). CI runs it after the
calm run. Each example passes, but for those in BREAKS, which are run too and have to fail: a reason that no longer
holds is an entry to delete.

    uv run python -I tools/rough_weather.py [SEED]"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEED = 1
BREAKS = {
    "examples/flows/test_order_flow.py::test_an_order_is_packed_and_shipped": "a bug in the example, found by "
    "stale_read: pack_handler reads the order that was just written without ConsistentRead, and finds none",
    "examples/flows/test_order_flow_stubs.py::test_an_order_is_packed_and_shipped": "the stub for the shipping message "
    'has "times": 1; a pack message that comes twice rightly sends it twice, so the test asks for calm weather',
}


def pytest(seed: int, *args: str, folder: str = ".") -> int:
    weather = ("--mockkit-weather=rough", f"--mockkit-seed={seed}")
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args, *weather]
    print("$", " ".join(command[1:]), flush=True)
    return subprocess.run(command, cwd=ROOT / folder).returncode


def main(argv: list[str]) -> int:
    seed = int(argv[0]) if argv else SEED
    problems = []
    left_out = [f"--deselect={name}" for name in BREAKS]
    if pytest(seed, "-q", "-c", "pyproject.toml", "examples", *left_out):
        problems.append("an example fails in rough weather: a bug, or a line for BREAKS with the reason")
    if pytest(seed, "-q", "-c", "pytest.ini", folder="examples/auto"):  # it has settings of its own
        problems.append("examples/auto fails in rough weather")
    for name, reason in BREAKS.items():
        if pytest(seed, "-q", "-c", "pyproject.toml", "--tb=no", name) != 1:  # 1: tests ran, and some failed
            problems.append(f"{name} no longer fails, or did not run; take it out of BREAKS ({reason})")
    print("\n".join(problems) or f"rough weather, seed {seed}: the examples do as they should")
    return bool(problems)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
