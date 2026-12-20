"""docs/python-tests.md: the files it quotes are the example's files, and the failure messages it quotes are what the
example really says when its files are changed that way."""

import json
import re
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOC = (ROOT / "docs" / "python-tests.md").read_text()
UNPAID = "mocks/test_order_shipper/test_unpaid_order_is_skipped.json"


def test_the_quoted_files_equal_the_example():
    blocks = re.findall(r"<!-- file: ([^ ]+) -->\n```\w*\n(.*?)\n```", DOC, re.S)
    assert len(blocks) == 5
    for ref, code in blocks:
        assert code == (ROOT / ref).read_text().rstrip(), ref


def edit_json(path, change):
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))


def wrong_order(p):
    edit_json(p / UNPAID, lambda d: d["aws"][0]["match"]["Key"].update(pk="o-3"))


def extra_stub(p):
    edit_json(
        p / UNPAID,
        lambda d: d["aws"].append({"service": "sqs", "operation": "SendMessage", "response": {"MessageId": "m"}}),
    )


def wrong_count(p):
    edit_json(p / UNPAID, lambda d: d["expect"]["calls"].update({"dynamodb.GetItem": 2}))


def no_file(p):
    (p / "mocks" / "missing.json").unlink()


@pytest.mark.parametrize(
    "edit, quoted",
    [
        (wrong_order, "match.Key.pk.S: stub wants 'o-3', request has 'o-2'"),
        (extra_stub, "unused stub test_unpaid_order_is_skipped.json#aws[1]"),
        (wrong_count, "expect.calls: dynamodb.GetItem: wanted exactly 2 calls, got 1 (#1)"),
        (no_file, "missing.json: [Errno 2] No such file or directory"),
    ],
    ids=["differs", "unused", "expect", "missing-file"],
)
def test_the_example_fails_with_the_message_the_doc_quotes(pytester, edit, quoted):
    assert quoted.split(" (#1)")[0] in DOC.replace("`", "") or quoted.split(": [Errno")[0] in DOC
    shutil.copytree(ROOT / "examples" / "pyjson", pytester.path / "pj")
    edit(pytester.path / "pj")
    r = pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider", "pj")
    assert r.ret != 0
    assert quoted in "\n".join(r.outlines)


def test_the_unchanged_example_passes(pytester):
    shutil.copytree(ROOT / "examples" / "pyjson", pytester.path / "pj")
    pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider", "pj").assert_outcomes(passed=4)
