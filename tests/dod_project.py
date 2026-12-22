"""A small project with the real tools/ and the real CI options, for the tests of the definition-of-done tools: trying a
cheat on this repository itself would take its whole test run each time."""

import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = '"""The product."""\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n'
TESTS = """from app import add


def test_add():
    assert add(1, 2) == 3


def test_add_negative():
    assert add(1, -2) == -1
"""
PYPROJECT = """[tool.pytest.ini_options]
testpaths = ["tests", "examples", "conformance"]
addopts = "-ra --strict-markers --strict-config"
xfail_strict = true
"""


def make(root: Path) -> Path:
    """The project at root: src/mockkit/app.py, two tests, an AWS snapshot, the tools and their lists."""
    files = {
        "src/mockkit/app.py": APP,
        "src/mockkit/pytest_plugin.py": "",
        "tests/conftest.py": "import sys\nfrom pathlib import Path\n\n"
        'sys.path.insert(0, str(Path(__file__).parents[1] / "src" / "mockkit"))\n',
        "tests/test_app.py": TESTS,
        "examples/test_example.py": "def test_example():\n    pass\n",
        "conformance/snapshots/aws/add.json": '{"observed": 3}\n',
        "pyproject.toml": PYPROJECT,
        "README.md": "# A project\n",
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    shutil.copytree(ROOT / "tools", root / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    spec = json.loads((ROOT / "tools/freeze-list.json").read_text(encoding="utf-8"))
    pytest = ["-m", "pytest", "-q", "-c", "pyproject.toml", "--junitxml={junit}", "-o", "junit_family=xunit1"]
    spec["environment"] = None  # no uv.lock here: the Python that runs the tests has pytest
    spec["checks"] = [pytest, *[c for c in spec["checks"] if c[0] == "-I"]]
    (root / "tools/freeze-list.json").write_text(json.dumps(spec), encoding="utf-8")
    counts = json.loads((ROOT / "docs/data/test-counts.json").read_text(encoding="utf-8"))
    counts["counts"] = {"tests/test_app.py": 2, "examples/test_example.py": 1}
    (root / "docs/data").mkdir(parents=True)
    (root / "docs/data/test-counts.json").write_text(json.dumps(counts), encoding="utf-8")
    return root
