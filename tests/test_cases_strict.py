"""JSON cases and match operators: what looked like a check and checked less (or nothing). Each test has the wrong
input that used to pass, and a control that must still pass."""

import json
import sys
import types

import pytest

from mockkit import Kit, MockError, cases, scene, spec
from mockkit.cases import CaseFailed, diff

SVC = types.ModuleType("strict_svc")
exec(  # the code under test, as a module a case can name
    """
import contextlib, functools

def text(): return '{"id": "o-1", "secret": "leak"}'
def obj(): return {"id": "o-1"}
def items(): return [{"a": 1, "b": 2}]
def fail(kind, message=""): raise {"value": ValueError, "key": KeyError, "mine": Refused}[kind](message)
def need(order): return {"order": order}
def inner(order): return need(ordre=order)
def handler_without_context(event): return event

class Refused(ValueError): pass

class Outer:
    class Refused(ValueError): pass
    @staticmethod
    def fail(): raise Outer.Refused("nested")

def with_db(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs): return fn("db", *args, **kwargs)
    return run

@with_db
def injected(db, order): raise TypeError("order must be a number")

async def later(n):
    if n < 0: raise ValueError("negative")
    return {"n": n}

def put():
    import boto3
    boto3.client("dynamodb").put_item(TableName="t", Item={"pk": {"S": "a"}})

def next_page(token):
    import boto3
    return boto3.client("textract").get_document_analysis(JobId="j", NextToken=token)["Blocks"]

def context(event, ctx):
    return [ctx.function_name, ctx.get_remaining_time_in_millis(), ctx.tenant]

not_a_function = 7

def send_three():
    import boto3
    for _ in range(3):
        boto3.client("sqs").send_message(QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/q", MessageBody="x")
""",
    SVC.__dict__,
)
OPS = {"$json": {"id": "o-1"}}


@pytest.fixture(autouse=True)
def svc(monkeypatch):
    monkeypatch.setitem(sys.modules, "strict_svc", SVC)


@pytest.fixture
def load(tmp_path):
    def make(case, target="obj", files=None, **top):
        for name, content in (files or {}).items():
            (tmp_path / name).write_text(content if isinstance(content, str) else json.dumps(content))
        doc = {"call": f"strict_svc:{target}", "cases": [{"name": "c", **case}], **top}
        (tmp_path / "t.cases.json").write_text(json.dumps(doc))
        return cases.load(tmp_path / "t.cases.json")[0]

    return make


# -- $json and $unordered compare exactly --------------------


def test_json_in_an_expected_output_is_exact_and_partial_relaxes_it(load):
    with pytest.raises(CaseFailed, match=r"output \(as JSON\): unexpected key\(s\) \['secret'\]"):
        cases.run(load({"output": OPS}, "text"))
    cases.run(load({"output": OPS, "partial": True}, "text"))
    cases.run(load({"output": {"$json": {"id": "o-1", "secret": "leak"}}}, "text"))


def test_json_says_so_when_the_value_is_not_text_or_not_json(load):
    with pytest.raises(CaseFailed, match=r"\$json.*text that holds JSON.*got \{"):
        cases.run(load({"output": OPS}))
    assert "not valid JSON" in diff({"$json": {}}, "{oops")
    assert "not valid JSON" in diff({"$json": {"a": 1}}, '{"a": NaN}')
    assert "expected 1, got true" in diff({"$json": {"a": 1}}, '{"a": true}')


def test_unordered_in_an_expected_output_is_exact_and_partial_relaxes_it(load):
    with pytest.raises(CaseFailed, match=r"no item.*\{\"a\": 1\}"):
        cases.run(load({"output": {"$unordered": [{"a": 1}]}}, "items"))
    cases.run(load({"output": {"$unordered": [{"a": 1}]}, "partial": True}, "items"))
    assert diff({"$unordered": [1, 2]}, [2, 1]) is None
    assert "2 item(s), got 3" in diff({"$unordered": [1, 2]}, [2, 1, 1])
    assert "a list" in diff({"$unordered": [1]}, {"1": 1})
    # each expected item needs its own partner, also when a loose item could take the partner of a strict one
    assert diff({"$unordered": [{"$regex": "a"}, "a"]}, ["a", "ba"]) is None


def test_a_stub_match_keeps_the_partial_rules():
    assert spec.matches({"$json": {"id": 1}}, '{"id": 1, "x": 2}')
    assert spec.matches({"$json": {"id": 1}}, {"id": 1, "x": 2})  # a Lambda payload was read as JSON already
    assert spec.matches({"$unordered": [{"a": 1}]}, [{"a": 1, "b": 2}])


# -- $exists and $regex are checked when the file is loaded --------------------

BAD_OPERATORS = [
    ({"id": {"$exists": "false"}}, r"`\$exists` takes true or false, got 'false'"),
    ({"id": {"$exists": 0}}, r"`\$exists` takes true or false, got 0"),
    ({"id": {"$exists": None}}, r"`\$exists` takes true or false, got None"),
    ({"id": {"$regex": ""}}, r"empty `\$regex`"),
    ({"id": {"$regex": "("}}, "not a valid regular expression"),
    ({"id": {"$regex": "^o", "x": 1}}, "stands alone"),
    ({"id": {"$unordered": "ab"}}, "takes a list"),
]


@pytest.mark.parametrize("output, text", BAD_OPERATORS)
def test_an_operator_that_cannot_check_is_refused_at_load_in_every_file(load, tmp_path, output, text):
    for case in ({"output": output}, {"output_file": "out.json"}):
        with pytest.raises(MockError, match=text):
            load(case, files={"out.json": output})
    stub = {"service": "dynamodb", "operation": "GetItem", "match": {"Key": output}, "response": {}}
    with pytest.raises(MockError, match=text):
        Kit().load_doc({"aws": [stub]})
    with pytest.raises(MockError, match=text):
        Kit().load_doc({"http": [{"path": "/x", "match": {"json": output}, "json": {}}]})
    for part in ("queues", "tables"):
        with pytest.raises(MockError, match=text):
            Kit().load_doc({"expect": {part: {"jobs": [output]}}})


def test_verify_refuses_a_bad_operator_that_would_make_never_pass():
    with Kit(settle=0) as kit:
        with pytest.raises(MockError, match=r"`\$exists` takes true or false"):
            kit.verify("sqs.SendMessage", times=0, match={"MessageBody": {"$exists": "false"}})
        kit.verify("sqs.SendMessage", times=0, match={"MessageBody": {"$exists": False}})


def test_exists_true_works_in_expect():
    assert scene.same({"id": {"$exists": True}, "n": 1}, {"id": "r-7", "n": 1})
    assert not scene.same({"id": {"$exists": True}, "n": 1}, {"n": 1})
    assert not scene.same({"id": {"$exists": True}}, {"id": "r-7", "n": 1})


def test_a_regex_searches_anywhere_and_dollar_allows_a_last_newline():
    """Python's re.search, as docs/reference.md says; `\\Z` is the strict end."""
    assert diff({"$regex": "queued"}, "not queued at all") is None
    assert diff({"$regex": "^queued$"}, "queued\n") is None
    assert diff({"$regex": r"^queued\Z"}, "queued\n") is not None


# -- raises --------------------


@pytest.mark.parametrize("kind", ["Exception", "BaseException", "object", "builtins.Exception"])
def test_a_raises_that_any_error_satisfies_is_refused_unless_match_says_more(load, kind):
    for more in ({}, {"match": ".*"}):
        with pytest.raises(MockError, match="passes for any error"):
            load({"raises": {"type": kind, **more}}, "fail")
    cases.run(load({"input": ["value", "no stock"], "raises": {"type": kind, "match": "no stock"}}, "fail"))


def test_an_empty_raises_match_is_refused(load):
    with pytest.raises(MockError, match="empty `match`"):
        load({"raises": {"type": "KeyError", "match": ""}}, "fail")


@pytest.mark.parametrize(
    "kind, ok",
    [
        ("ValueError", True),  # a parent class, by name
        ("builtins.ValueError", True),
        ("Refused", True),
        ("strict_svc.Refused", True),
        ("botocore.ValueError", False),
        ("strict_svc.ValueError", False),
        ("other.Refused", False),
        ("KeyError", False),
    ],
)
def test_a_dotted_type_names_the_module_too(load, kind, ok):
    c = load({"input": ["mine", "x"], "raises": {"type": kind}}, "fail")
    if ok:
        cases.run(c)
    else:
        with pytest.raises(CaseFailed, match=rf"raised strict_svc\.Refused: x; expected {kind}"):
            cases.run(c)


def test_a_nested_class_and_a_name_re_exported_by_a_package_match(load):
    cases.run(load({"raises": {"type": "strict_svc.Outer.Refused"}}, "Outer.fail"))
    with pytest.raises(CaseFailed):
        cases.run(load({"raises": {"type": "strict_svc.Refused"}}, "Outer.fail"))
    import requests

    assert requests.HTTPError.__module__ == "requests.exceptions"
    assert cases._error_matches(requests.HTTPError("x"), {"type": "requests.HTTPError"}) is None


def test_an_aws_error_is_checked_by_its_class_or_by_the_code_in_its_message(load):
    code = "ConditionalCheckFailedException"
    stub = {"service": "dynamodb", "operation": "PutItem", "error": {"code": code, "message": "no"}}
    mock = {"m.json": {"aws": [stub]}}
    for want in (
        {"type": "botocore.exceptions.ClientError", "match": rf"\({code}\)"},
        {"type": "ClientError", "match": rf"\({code}\)"},
        {"type": code},
    ):
        cases.run(load({"raises": want, "mocks": "m.json"}, "put", mock))
    with pytest.raises(CaseFailed, match="does not match"):
        cases.run(
            load({"raises": {"type": "ClientError", "match": r"\(ThrottlingException\)"}, "mocks": "m.json"}, "put")
        )


@pytest.mark.parametrize("raises", [{"type": "TypeError"}, {"type": "Exception", "match": "argument"}])
def test_an_input_that_does_not_fit_the_function_is_an_input_error(load, raises):
    for expected in ({"raises": raises}, {"output": 1}):
        with pytest.raises(CaseFailed, match=r"the input does not fit strict_svc:need\(order\).*ordre"):
            cases.run(load({"input": {"ordre": 1}, **expected}, "need"))
    with pytest.raises(CaseFailed, match=r"does not fit strict_svc:injected"):  # also behind a decorator
        cases.run(load({"input": [], "raises": raises}, "injected"))
    with pytest.raises(CaseFailed, match=r"does not fit.*called with \(event, context\)"):
        cases.run(load({"lambda": "strict_svc:handler_without_context", "raises": raises}))


def test_a_type_error_from_inside_the_function_is_still_its_outcome(load):
    cases.run(load({"input": [1], "raises": {"type": "TypeError", "match": "ordre"}}, "inner"))
    cases.run(load({"input": [1], "raises": {"type": "TypeError", "match": "must be a number"}}, "injected"))


# -- checks that check nothing, and keys given twice --------------------


def test_an_empty_partial_output_is_refused(load):
    for case in ({"output": {}}, {"output_file": "out.json"}):
        with pytest.raises(MockError, match="any object passes"):
            load({**case, "partial": True}, files={"out.json": {}})
    cases.run(load({"output": {"id": {"$exists": True}}, "partial": True}))
    with pytest.raises(CaseFailed, match="unexpected key"):  # without `partial` it says "an empty object"
        cases.run(load({"output": {}}))


@pytest.mark.parametrize("expect", [{}, {"calls": {}}, {"queues": {}, "calls": {"sqs.SendMessage": 0}}])
def test_an_empty_expect_is_refused(expect):
    with pytest.raises(MockError, match="is empty, so it checks nothing"):
        Kit().load_doc({"expect": expect})


def test_an_expect_that_says_nothing_is_there_is_a_check():
    Kit().load_doc({"resources": {"queues": ["jobs"]}, "expect": {"queues": {"jobs": []}}})


TWICE = '{"call": "strict_svc:obj", "cases": [{"name": "a", "output": 1}], "cases": [{"name": "b", "output": 2}]}'
TWICE_IN = '{"call": "strict_svc:obj", "cases": [{"name": "a", "output": {"id": 1}, "output": {"id": "o-1"}}]}'


def test_a_key_given_twice_in_a_cases_file_is_a_load_error(tmp_path, load):
    f = tmp_path / "d.cases.json"
    f.write_text(TWICE)
    with pytest.raises(MockError, match=r"d.cases.json.*the key \"cases\" is given twice at the top level"):
        cases.load(f)
    f.write_text(TWICE_IN)
    with pytest.raises(MockError, match=r"\"output\" is given twice in cases\[0\]"):
        cases.load(f)
    for key in ("input_file", "output_file"):
        case = {"output": 1, "input_file": "x.json"} if key == "input_file" else {"output_file": "x.json"}
        with pytest.raises(MockError, match=rf"{key}.*\"a\" is given twice in k\[1\]"):
            load(case, files={"x.json": '{"k": [1, {"a": 1, "a": 2}]}'})


def test_a_key_given_twice_in_a_mock_file_is_a_load_error(tmp_path):
    (tmp_path / "m.json").write_text(
        '{"aws": [{"service": "sqs", "operation": "SendMessage", "times": 1, "times": 9}]}'
    )
    for kw in ({}, {"fill": True}):
        with pytest.raises(MockError, match=r"mock file .*m.json: the key \"times\" is given twice in aws\[0\]"):
            Kit(tmp_path / "m.json", **kw)
    (tmp_path / "body.json").write_text('{"MessageId": "1", "MessageId": "2"}')
    stub = {"service": "sqs", "operation": "SendMessage", "response_file": "body.json"}
    with pytest.raises(MockError, match=r"response_file: .*\"MessageId\" is given twice at the top level"):
        Kit(base=tmp_path).load_doc({"aws": [stub]})


# -- the rest --------------------


def test_input_and_input_file_together_are_refused(load):
    with pytest.raises(MockError, match="use `input` or `input_file`, not both"):
        load({"input": [1], "input_file": "in.json", "output": 1}, files={"in.json": [1]})
    with pytest.raises(MockError, match="use `event` or `event_file`, not both"):
        load(
            {"lambda": "strict_svc:handler_without_context", "event": {}, "event_file": "e.json", "output": 1},
            files={"e.json": {}},
        )


def test_an_async_function_is_awaited(load):
    cases.run(load({"input": [2], "output": {"n": 2}}, "later"))
    cases.run(load({"input": [-1], "raises": {"type": "ValueError", "match": "negative"}}, "later"))
    with pytest.raises(CaseFailed, match="output.n: expected 3, got 2"):
        cases.run(load({"input": [2], "output": {"n": 3}}, "later"))


def test_every_json_file_of_the_repository_has_unique_keys():
    from pathlib import Path

    files = [f for f in (Path(__file__).resolve().parents[1] / "examples").rglob("*.json")]
    assert len(files) > 50
    for f in files:
        spec.read_file(f)


def test_a_stub_answers_every_call_until_times_or_expect_calls_says_how_often(load):
    send = {"service": "sqs", "operation": "SendMessage", "response": {"MessageId": "m"}}
    case = {"output": None, "mocks": "m.json"}
    cases.run(load(case, "send_three", {"m.json": {"aws": [send]}}))
    with pytest.raises(MockError, match="wanted exactly 1 call"):
        cases.run(load(case, "send_three", {"m.json": {"aws": [send], "expect": {"calls": {"sqs.SendMessage": 1}}}}))
    with pytest.raises(MockError, match="used up"):
        cases.run(load(case, "send_three", {"m.json": {"aws": [{**send, "times": 1}]}}))


# -- found by planting one bug at a time in cases.py: none of these had a test --------------------


def test_the_shape_of_a_cases_file_is_checked(load):
    for case, top, text in (
        ({"output": 1}, {"path": "src"}, "`path` must be a list of folders"),
        ({"output": 1}, {"path": [1]}, "`path` must be a list of folders"),
        ({"output": 1, "input": {"args": "ab"}}, {}, "`args` must be a list and `kwargs` an object"),
        ({"output": 1, "input": {"kwargs": [1]}}, {}, "`args` must be a list and `kwargs` an object"),
        ({"output": 1, "lambda": "strict_svc:context", "context": [1]}, {}, "`context` must be an object"),
        ({"raises": {"type": "KeyError", "code": "x"}}, {}, "`raises` is"),
        ({"raises": {"match": "x"}}, {}, "`raises` is"),
    ):
        with pytest.raises(MockError, match=text):
            load(case, **top)
    with pytest.raises(MockError, match="is not a function"):
        cases.run(load({"output": 7}, "not_a_function"))


def test_a_missing_key_or_a_shorter_list_fails_also_with_partial():
    for partial in (False, True):
        assert "output.b: missing" in diff({"a": 1, "b": 2}, {"a": 1}, partial=partial)
        assert "expected 1 item(s), got 2" in diff([1], [1, 2], partial=partial)
        assert "expected 2 item(s), got 1" in diff([1, 2], [1], partial=partial)


def test_partial_reaches_nested_objects_and_lists():
    want, got = {"a": {"b": [{"c": 1}]}}, {"a": {"b": [{"c": 1, "x": 0}], "y": 0}, "z": 0}
    assert diff(want, got, partial=True) is None
    assert "unexpected key(s)" in diff(want, got)


def test_a_stub_problem_is_never_the_error_a_case_expects(load):
    stub = {"service": "textract", "operation": "GetDocumentAnalysis", "response": {"Blocks": []}}
    mock = {"m.json": {"aws": [{**stub, "paged": {"list": "Blocks", "size": 5}}]}}
    c = load({"input": ["other"], "mocks": "m.json", "raises": {"type": "MockError"}}, "next_page", mock)
    with pytest.raises(MockError, match="was not issued by this stub"):
        cases.run(c)


def test_the_context_fields_of_a_lambda_case_reach_the_handler(load):
    context = {"function_name": "worker", "timeout": 9, "tenant": "t-1"}
    cases.run(load({"lambda": "strict_svc:context", "context": context, "output": ["worker", 9000, "t-1"]}))


def test_a_case_may_name_its_own_target(load):
    cases.run(load({"call": "strict_svc:items", "output": [{"a": 1, "b": 2}]}, "obj"))


def test_a_built_in_function_may_raise_type_error(load):
    cases.run(load({"call": "operator:add", "input": [1, "x"], "raises": {"type": "TypeError"}}))


def test_a_run_leaves_the_process_as_it_was(load, tmp_path, monkeypatch):
    """Two folders may hold a module of the same name; the next file must import its own."""
    import os

    for k in ("AWS_DEFAULT_REGION", "AWS_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(k, raising=False)
    for folder in ("one", "two"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "same_name.py").write_text(
            f"import os\ndef where(): return ['{folder}', os.environ['AWS_ACCESS_KEY_ID']]\n"
        )
    before = (list(sys.path), dict(os.environ))
    for folder in ("one", "two"):
        cases.run(load({"call": "same_name:where", "output": [folder, "testing"]}, path=[folder]))
    assert (sys.path, dict(os.environ)) == before and "same_name" not in sys.modules
