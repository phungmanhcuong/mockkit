"""docs/event-sources.md shows the real example and names every builder."""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "docs/event-sources.md").read_text()
sys.path.insert(0, str(ROOT / "tools"))
import gen_docs  # noqa: E402


def test_the_page_shows_the_real_example():
    ((ref, code),) = re.findall(r"<!-- function: ([^ ]+) -->\n```python\n(.*?)\n```", PAGE, re.S)
    file, name = ref.split("::")
    assert code == gen_docs.functions(ROOT / file)[name]


BUILDERS = ("rest_api", "http_api", "function_url", "alb", "dynamodb_stream", "kinesis", "s3", "s3_test_event")


@pytest.mark.parametrize("name", BUILDERS)
def test_the_page_names_every_builder(name):
    assert f"sources.{name}(" in PAGE
    assert name in (ROOT / "docs/reference.md").read_text()
