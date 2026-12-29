"""Tests written in JSON (`*.cases.json`): input and expected output in files, mocks in mock files. The collector is the
pytest plugin; every case is one test. Each failure mode has a test that must fail with a message that names the case,
the input and the first difference."""

import json

import pytest

from mockkit import cases as cases_mod
from mockkit.spec import MockError

pytestmark = pytest.mark.usefixtures("weak_stubs")  # the stubs here are weak on purpose

PURE = """
def add(a, b=0):
    return {"sum": a + b, "tags": ["x", "y"], "at": "2026-12-20T10:00:00Z", "n": 1}

def boom(msg):
    raise KeyError(msg)

def handler(event, context):
    return {"echo": event, "fn": context.function_name, "id": context.aws_request_id,
            "left": context.get_remaining_time_in_millis()}

def nothing():
    return None
"""


@pytest.fixture
def project(pytester, monkeypatch):
    monkeypatch.syspath_prepend(pytester.path)
    pytester.makeini("[pytest]\nfilterwarnings = error")

    def make(doc, files=None, svc=PURE, *args):
        pytester.makepyfile(svc=svc)
        for name, content in (files or {}).items():
            path = pytester.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content if isinstance(content, str) else json.dumps(content))
        (pytester.path / "t.cases.json").write_text(json.dumps(doc))
        return pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider", *args)

    return make


def one(case, **top):
    return {"call": "svc:add", "path": ["."], "cases": [{"name": "c", **case}], **top}


# -- must pass -------------------------------------------------------------------------------------------------------


def test_the_input_forms_all_reach_the_function(project):
    r = project(
        {
            "call": "svc:add",
            "path": ["."],
            "cases": [
                {
                    "name": "list",
                    "input": [1, 2],
                    "output": {"sum": 3, "tags": ["x", "y"], "at": {"$regex": "^2026"}, "n": 1},
                },
                {
                    "name": "kwargs",
                    "input": {"a": 1, "b": 5},
                    "output": {"sum": 6, "tags": ["x", "y"], "at": {"$regex": "Z$"}, "n": 1},
                },
                {"name": "both", "input": {"args": [1], "kwargs": {"b": 2}}, "partial": True, "output": {"sum": 3}},
                {"name": "file", "input_file": "in.json", "partial": True, "output": {"sum": 9}},
                {"name": "default", "input": [4], "partial": True, "output": {"sum": 4}},
            ],
        },
        {"in.json": {"args": [4, 5]}},
    )
    r.assert_outcomes(passed=5)


def test_expected_output_can_come_from_a_file_and_use_operators(project):
    out = {"sum": 3, "tags": {"$unordered": ["y", "x"]}, "at": {"$regex": "^2026-12-20T"}, "n": {"$exists": True}}
    r = project(one({"input": [1, 2], "output_file": "out.json"}), {"out.json": out})
    r.assert_outcomes(passed=1)


def test_an_expected_error_passes_when_type_and_message_match(project):
    r = project(one({"input": ["no order o-9"], "raises": {"type": "KeyError", "match": "o-9"}}, call="svc:boom"))
    r.assert_outcomes(passed=1)


def test_a_none_result_can_be_expected(project):
    r = project(one({"input": [], "output": None}, call="svc:nothing"))
    r.assert_outcomes(passed=1)


def test_a_lambda_case_gets_the_event_and_a_context(project):
    r = project(
        {
            "lambda": "svc:handler",
            "path": ["."],
            "cases": [
                {
                    "name": "h",
                    "event": {"a": 1},
                    "context": {"function_name": "worker"},
                    "output": {"echo": {"a": 1}, "fn": "worker", "id": {"$regex": "^0{8}-"}, "left": 3000},
                }
            ],
        }
    )
    r.assert_outcomes(passed=1)


def test_a_lambda_event_can_come_from_a_file(project):
    r = project(
        {
            "lambda": "svc:handler",
            "path": ["."],
            "cases": [{"name": "h", "event_file": "e.json", "partial": True, "output": {"echo": {"k": 2}}}],
        },
        {"e.json": {"k": 2}},
    )
    r.assert_outcomes(passed=1)


def test_cases_are_selectable_by_name(project):
    doc = {
        "call": "svc:add",
        "path": ["."],
        "cases": [
            {"name": "alpha", "input": [1], "partial": True, "output": {"sum": 1}},
            {"name": "beta", "input": [2], "partial": True, "output": {"sum": 999}},
        ],
    }
    project(doc).assert_outcomes(passed=1, failed=1)


# -- mocks and the end-of-test checks come from the mock file ----------------------------------------------------------

AWS_SVC = """
import boto3, json
def ship(order):
    item = boto3.client("dynamodb").get_item(TableName="orders", Key={"pk": {"S": order}}).get("Item")
    if item is None:
        raise KeyError(order)
    boto3.client("sqs").send_message(QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/q", MessageBody=order)
    return "queued"
"""
GET = {
    "service": "dynamodb",
    "operation": "GetItem",
    "plain": True,
    "match": {"Key": {"pk": "o-1"}},
    "response": {"Item": {"pk": "o-1"}},
}
SEND = {"service": "sqs", "operation": "SendMessage", "response": {"MessageId": "m-1"}}


def aws(case, mock, project, **top):
    return project(
        {"call": "svc:ship", "path": ["."], "cases": [{"name": "c", "mocks": "m.json", **case}]},
        {"m.json": mock},
        AWS_SVC,
    )


def test_the_mock_file_answers_the_calls_of_the_function(project):
    aws({"input": ["o-1"], "output": "queued"}, {"aws": [GET, SEND]}, project).assert_outcomes(passed=1)


def test_the_expect_section_of_the_mock_file_runs_at_the_end(project):
    mock = {"aws": [GET, SEND], "expect": {"calls": {"sqs.SendMessage": 1}}}
    aws({"input": ["o-1"], "output": "queued"}, mock, project).assert_outcomes(passed=1)
    bad = {"aws": [GET, SEND], "expect": {"calls": {"sqs.SendMessage": 2}}}
    r = aws({"input": ["o-1"], "output": "queued"}, bad, project)
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*expect.calls*"])


# -- must fail, saying why -------------------------------------------------------------------------------------------


def test_a_wrong_output_fails_and_shows_case_input_expected_and_actual(project):
    r = project(one({"input": [1, 2], "output": {"sum": 4, "tags": ["x", "y"], "at": {"$regex": "."}, "n": 1}}))
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*case 'c'*", "*input: *", "*output.sum: expected 4, got 3*", "*expected:*", "*actual:*"])


def test_extra_keys_fail_unless_the_case_says_partial(project):
    r = project(one({"input": [1, 2], "output": {"sum": 3}}))
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*unexpected key(s)*partial*"])


def test_a_bool_is_not_a_number(project):
    r = project(one({"input": [1, 2], "partial": True, "output": {"n": True}}))  # `add` returns {"n": 1}
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*output.n: expected true, got 1*"])


def test_a_wrong_error_type_message_or_no_error_fails(project):
    for raises, call, text in (
        ({"type": "ValueError"}, "svc:boom", "expected ValueError"),
        ({"type": "KeyError", "match": "zzz"}, "svc:boom", "does not match"),
        ({"type": "KeyError"}, "svc:add", "but the function returned"),
    ):
        r = project(one({"input": ["o-1"] if call == "svc:boom" else [1], "raises": raises}, call=call))
        r.assert_outcomes(failed=1)
        r.stdout.fnmatch_lines([f"*{text}*"])


def test_an_unexpected_exception_fails_with_its_message(project):
    r = project(one({"input": ["boom"], "output": 1}, call="svc:boom"))
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*the function raised KeyError*boom*"])


def test_an_aws_call_with_no_mock_fails_the_case(project):
    r = project(
        {"call": "svc:ship", "path": ["."], "cases": [{"name": "c", "input": ["o-1"], "output": "queued"}]},
        None,
        AWS_SVC,
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*no stub for dynamodb.GetItem*"])


def test_an_unused_stub_fails_the_case(project):
    r = aws(
        {"input": ["o-1"], "output": "queued"},
        {"aws": [GET, SEND, {**SEND, "operation": "SendMessageBatch", "response": {}}]},
        project,
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*unused stub*"])


@pytest.mark.parametrize(
    "doc, text",
    [
        ({"call": "svc:add", "cases": [{"name": "c", "input": [1]}]}, "exactly one of `output`"),
        (
            {"call": "svc:add", "cases": [{"name": "c", "input": [1], "output": 1, "raises": {"type": "X"}}]},
            "exactly one of `output`",
        ),
        ({"call": "svc:add", "cases": [{"name": "c", "output": 1, "outputs": 2}]}, "unknown key"),
        ({"call": "svc:add", "cases": [{"name": "c", "output": 1, "mocks": "nope.json"}]}, "does not exist"),
        ({"call": "svc:add", "cases": [{"name": "c", "output": 1, "input_file": "nope.json"}]}, "No such file"),
        (
            {"call": "svc:add", "cases": [{"name": "c", "output": 1}, {"name": "c", "output": 2}]},
            "two cases have this name",
        ),
        ({"cases": [{"name": "c", "output": 1}]}, "exactly one of `call` and `lambda`"),
        ({"call": "add", "cases": [{"name": "c", "output": 1}]}, "module:function"),
        ({"call": "svc:add", "cases": []}, "non-empty list"),
        ({"call": "svc:add", "cases": [{"output": 1}]}, "needs a `name`"),
        ({"call": "svc:add", "cases": [{"name": "c", "output": 1, "event": {}}]}, "is for a Lambda case"),
        ({"lambda": "svc:handler", "cases": [{"name": "c", "output": 1, "input": [1]}]}, "takes `event`"),
        (
            {"call": "svc:add", "cases": [{"name": "c", "output": 1, "raises": {"type": "X"}}]},
            "exactly one of `output`",
        ),
        ({"call": "svc:add", "cases": [{"name": "c", "raises": {"type": "X", "match": "("}}]}, "regular expression"),
        (
            {"call": "svc:add", "cases": [{"name": "c", "output": 1, "partial": "yes"}]},
            "`partial` must be true or false",
        ),
        ({"call": "svc:add", "extra": 1, "cases": [{"name": "c", "output": 1}]}, "unknown key"),
    ],
)
def test_a_mistake_in_the_file_is_a_collection_error_with_the_reason(project, doc, text):
    r = project(doc)
    r.assert_outcomes(errors=1)
    r.stdout.fnmatch_lines([f"*{text}*"])


def test_an_import_problem_names_the_missing_path(project):
    r = project({"call": "nomodule:f", "cases": [{"name": "c", "output": 1}]})
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*cannot import 'nomodule'*`path`*"])


def test_load_returns_cases_with_their_parts(tmp_path):
    (tmp_path / "x.cases.json").write_text(
        json.dumps({"call": "m:f", "cases": [{"name": "a", "input": {"p": 1}, "output": 2}]})
    )
    (c,) = cases_mod.load(tmp_path / "x.cases.json")
    assert (c.name, c.target, c.kwargs, c.output, c.has_output) == ("a", "m:f", {"p": 1}, 2, True)
    with pytest.raises(MockError, match="not valid JSON"):
        (tmp_path / "bad.cases.json").write_text("{")
        cases_mod.load(tmp_path / "bad.cases.json")


def test_diff_reports_the_first_difference_with_a_path():
    assert cases_mod.diff({"a": [1, {"b": 2}]}, {"a": [1, {"b": 3}]}) == "output.a[1].b: expected 2, got 3"
    assert cases_mod.diff([1, 2], [1]).startswith("output: expected 2 item(s), got 1")
    assert cases_mod.diff({"a": {"$exists": False}}, {}) is None
    assert "present" in cases_mod.diff({"a": {"$exists": False}}, {"a": 1})
    assert cases_mod.diff(1, 1.0) is None and cases_mod.diff("1", 1) is not None


# -- the docs, the schema and the example agree with the code ------------------------------------------------------


def test_the_cases_doc_quotes_the_example_files():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    text = (root / "docs" / "cases.md").read_text()
    blocks = re.findall(r"<!-- file: ([^ ]+) -->\n```\w*\n(.*?)\n```", text, re.S)
    assert len(blocks) == 3
    for ref, code in blocks:
        assert code == (root / ref).read_text().rstrip(), ref


def test_the_schema_has_exactly_the_keys_the_loader_accepts_and_fits_the_example():
    from pathlib import Path

    import jsonschema

    from mockkit.cli import main

    root = Path(__file__).resolve().parent.parent
    schema = json.loads((root / "src" / "mockkit" / "schema" / "cases-file.schema.json").read_text())
    assert set(schema["properties"]) == cases_mod.FILE_KEYS
    assert set(schema["properties"]["cases"]["items"]["properties"]) == cases_mod.CASE_KEYS
    example = json.loads((root / "examples" / "cases" / "ship.cases.json").read_text())
    jsonschema.validate(example, schema)
    assert main(["schema", "--cases"]) == 0
