"""0.11: `mockkit fmt` writes mock files on fewer lines, with the same content."""

import json
from pathlib import Path

import boto3
import pytest

from mockkit import Kit, fmt
from mockkit.cli import main

STUB = {
    "service": "dynamodb",
    "operation": "GetItem",
    "plain": True,
    "match": {"TableName": "inventory", "Key": {"pk": "SKU#kettle"}},
    "response": {"Item": {"pk": "SKU#kettle", "qty": 12, "name": "Kettle", "tags": ["a", "b"], "note": "n" * 20}},
}
DOC = {"description": "an item", "aws": [STUB]}
SHORT = """{
  "description": "an item",
  "aws": [
    {
      "service": "dynamodb",
      "operation": "GetItem",
      "plain": true,
      "match": {"TableName": "inventory", "Key": {"pk": "SKU#kettle"}},
      "response": {
        "Item": {"pk": "SKU#kettle", "qty": 12, "name": "Kettle", "tags": ["a", "b"], "note": "%s"}
      }
    }
  ]
}
""" % ("n" * 20)


def test_what_fits_on_a_line_stays_on_it(tmp_path, capsys):
    file = tmp_path / "m.json"
    file.write_text(json.dumps(DOC, indent=2))
    assert main(["fmt", str(file)]) == 0
    assert file.read_text() == SHORT
    assert "m.json: 27 -> 14 lines" in capsys.readouterr().out
    assert main(["fmt", str(file)]) == 0 and file.read_text() == SHORT, "a second run changes nothing"
    assert "0 changed" in capsys.readouterr().out


def test_check_writes_nothing_and_says_which(tmp_path, capsys):
    file = tmp_path / "m.json"
    file.write_text(old := json.dumps(DOC, indent=2))
    assert main(["fmt", "--check", str(tmp_path)]) == 1
    assert file.read_text() == old and "1 mock files, 1 would change" in capsys.readouterr().out
    file.write_text(SHORT)
    assert main(["fmt", "--check", str(tmp_path)]) == 0


def test_numbers_text_and_key_order_stay_as_written():
    text = '{"b": 1.10, "a": 12345678901234567890123, "c": 1E5, "d": -0.0, "e": "\\u00e9\\n\\ud800 \\u2028", "f": null}'
    out = fmt.pretty(text)
    assert out == (
        '{\n  "b": 1.10,\n  "a": 12345678901234567890123,\n  "c": 1E5,\n  "d": -0.0,\n'
        '  "e": "\\u00e9\\n\\ud800 \\u2028",\n  "f": null\n}\n'
    )
    assert json.loads(out) == json.loads(text)
    assert 'é日本\u2028"' in fmt.pretty('{"a": "é日本\u2028"}'), "readable text stays readable"


def test_no_line_is_longer_than_the_width_when_it_can_be_cut():
    doc = {"aws": [{"operation": "X", "match": {f"k{i}": "v" * 10 for i in range(30)}}]}
    assert max(map(len, fmt.dumps(doc).splitlines())) <= fmt.WIDTH


def test_only_mock_files_are_touched(tmp_path):
    others = {
        "payload.json": {"path": "/x", "items": [1, 2]},
        "list.json": [1, 2],
        "package.json": {"name": "x", "env": {}},
        "http.json": {"http": "not stubs"},
        "server.json": {"http": [{"path": "/x"}], "port": 80},
        ".hidden/m.json": DOC,
        "node_modules/m.json": DOC,
    }
    mine = {"m.json": DOC, "deep/http.json": {"http": [{"path": "/x"}]}, "a.cases.json": {"cases": [{"name": "one"}]}}
    for name, doc in {**others, **mine}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(json.dumps(doc, indent=4))
    (tmp_path / "broken.json").write_text("{")
    (tmp_path / "m.jsonnet").write_text("{ aws: [] }")
    assert main(["fmt", str(tmp_path)]) == 0
    for name, doc in others.items():
        assert (tmp_path / name).read_text() == json.dumps(doc, indent=4), name
    for name, doc in mine.items():
        text = (tmp_path / name).read_text()
        assert json.loads(text) == doc and text != json.dumps(doc, indent=4), name


@pytest.mark.parametrize(
    ("name", "text", "said"),
    [
        ("m.json", "{", "m.json: "),
        ("m.json", '{"aws": [], "aws": []}', 'the key "aws" is given twice'),
        ("m.json", '{"name": "x"}', "not a mock file"),
        ("m.jsonnet", "{}", "only .json files are written"),
        (None, "", "no such file or folder"),
    ],
)
def test_what_it_cannot_write_is_said(tmp_path, capsys, name, text, said):
    file = tmp_path / (name or "gone.json")
    if name:
        file.write_text(text)
    assert main(["fmt", str(file)]) == 2
    assert said in capsys.readouterr().err
    assert not name or file.read_text() == text


def test_a_key_given_twice_in_a_folder_is_said_and_nothing_is_lost(tmp_path, capsys):
    text = '{"aws": [{"operation": "X", "operation": "Y"}]}'
    (tmp_path / "m.json").write_text(text)
    assert main(["fmt", str(tmp_path)]) == 2
    assert "given twice" in capsys.readouterr().err and (tmp_path / "m.json").read_text() == text


def test_every_example_keeps_its_content():
    """The mock files of this repository, as they are and written the old way."""
    files = list(fmt.find([Path(__file__).parents[1] / "examples"]))
    assert len(files) > 60
    for file in files:
        doc = json.loads(file.read_text(encoding="utf-8"))
        assert json.loads(fmt.dumps(doc)) == doc and fmt.pretty(json.dumps(doc, indent=1)) == fmt.dumps(doc)


def test_the_examples_are_written_this_way():
    assert fmt.run([Path(__file__).parents[1] / "examples"], check=True) == (
        ["73 mock files, 0 would change"],
        False,
    )


# -- the files mockkit writes itself ---------------------------------------------------------------------------------
def fill(path):
    with Kit(path, fill=True, settle=0) as kit:
        with kit.expect_no_stub(), pytest.raises(AssertionError):
            boto3.client("sqs", region_name="us-east-1").list_queues(QueueNamePrefix="a", MaxResults=5)
        kit.write_suggestions()
    return path.read_text()


def test_a_new_file_is_short_and_an_old_one_keeps_its_style(tmp_path):
    text = fill(tmp_path / "new.json")
    assert '"match": {"QueueNamePrefix": "a", "MaxResults": 5}' in text and text == fmt.pretty(text)
    stub = {"service": "sqs", "operation": "GetQueueUrl", "match": {"QueueName": "q"}, "lenient": True}
    for name, before in {
        "long": json.dumps({"aws": [stub]}, indent=2) + "\n",
        "short": fmt.dumps({"aws": [stub]}),
    }.items():
        file = tmp_path / f"{name}.json"
        file.write_text(before)
        after = fill(file)
        assert after.startswith(before.rstrip("]}\n ")), "the diff shows only the new stub"
        assert ('"match": {"QueueNamePrefix"' in after) == (name == "short")
