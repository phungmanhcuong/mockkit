"""0.11: the stories page says nothing false about optional stubs, and names no folder of the computer that wrote it."""

import json
from pathlib import Path

import pytest

from mockkit.stories_doc import render

SEND = {"service": "sqs", "operation": "SendMessage", "match": {}, "response": {"MessageId": "m"}}
TEST = """
import pytest
def test_x(story):
    story.given("a queue that may get news", stub={stub})
    result = story.when("nothing is sent", lambda: 1)
    with story.then("nothing happens"):
        assert result.value == 1
"""


@pytest.mark.parametrize("lenient", [True, False])
def test_an_optional_stub_that_was_not_used_is_no_failure(pytester, lenient):
    """The test passed and the page showed a red cross on the Given."""
    doc = {"aws": [{**SEND, "lenient": lenient}]}
    pytester.makepyfile(TEST.replace("{stub}", json.dumps(doc).replace("true", "True").replace("false", "False")))
    result = pytester.runpytest("--mockkit-stories=stories.md")
    result.assert_outcomes(passed=1, errors=0 if lenient else 1)
    page = pytester.path.joinpath("stories.md").read_text()
    assert ("❌ **Given**" in page) == (not lenient) and ("never used" in page) == (not lenient)
    assert "| **Total** | 1 | 1 | 1 | 0 | 0 |" in page if lenient else True


def test_the_page_names_no_folder_of_the_computer(pytester, monkeypatch):
    monkeypatch.setenv("HOME", str(pytester.path / "home"))
    monkeypatch.setenv("USERPROFILE", str(pytester.path / "home"))
    pytester.makepyfile(
        """
        import pathlib, pytest
        HERE = pathlib.Path(__file__).parent
        @pytest.mark.parametrize("file", [HERE / "scans" / "a.pdf", pathlib.Path.home() / "scans" / "b.pdf", HERE])
        def test_x(story, file):
            story.given(f"the file {file}")
            result = story.when("it is read", lambda: str(file))
            with story.then("it has a name"):
                assert result.value == "x", f"got {file}"
        """
    )
    pytester.runpytest("--mockkit-stories=docs/stories.md").assert_outcomes(failed=3)
    page = pytester.path.joinpath("docs/stories.md").read_text()
    assert str(pytester.path) not in page and str(pytester.path.resolve()) not in page
    assert "| scans/a.pdf |" in page and "| ~/scans/b.pdf |" in page and "| . |" in page


def test_a_mysql_stub_that_the_data_api_used_is_no_failure(pytester):
    pytester.makepyfile(
        """
        import boto3
        def test_x(story):
            row = {"sql": "SELECT 1", "columns": ["n"], "rows": [[1]], "data_api": True}
            story.given("one row", stub={"mysql": [row]})
            ask = dict(resourceArn="r" * 20, secretArn="s" * 20, sql="SELECT 1")
            client = boto3.client("rds-data", region_name="us-east-1")
            result = story.when("it is read", lambda: client.execute_statement(**ask)["records"])
            with story.then("it is there"):
                assert result.value == [[{"longValue": 1}]]
        """
    )
    pytester.runpytest("--mockkit-stories=stories.md").assert_outcomes(passed=1)
    assert "❌ **" not in pytester.path.joinpath("stories.md").read_text()


def test_a_folder_name_that_only_starts_like_the_project_stays():
    step = {"keyword": "Given", "status": "passed", "stubs": [], "detail": "", "late": False, "after": ""}
    record = dict.fromkeys(("feature", "title", "name", "case", "group", "about", "error", "reason"), "x")
    record |= {"file": "t.py", "line": 1, "nodeid": "t.py::t", "case_order": [], "params": {}, "status": "passed"}
    record["steps"] = [{**step, "text": "/work/shop-data/x, /work/shop/y"}]
    page = render([record], Path("/work/shop/docs/s.md"), Path("/work/shop"))
    assert "/work/shop-data/x, y" in page
