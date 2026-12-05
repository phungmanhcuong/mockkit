import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

collect_ignore = ["setup", "auto"]  # each runs with its own pytest.ini; tests/test_docs.py runs them that way
