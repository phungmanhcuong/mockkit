import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

collect_ignore = ["setup"]  # runs with its own pytest.ini (mockkit_offline); tests/test_docs.py runs it that way
