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


def test_verify_refuses_a_bad_operator_that_would_make_never_pass():
    with Kit(settle=0) as kit:
        with pytest.raises(MockError, match=r"`\$exists` takes true or false"):
            kit.verify("sqs.SendMessage", times=0, match={"MessageBody": {"$exists": "false"}})
        kit.verify("sqs.SendMessage", times=0, match={"MessageBody": {"$exists": False}})


def test_exists_true_works_in_expect():
    assert scene.same({"id": {"$exists": True}, "n": 1}, {"id": "r-7", "n": 1})
    assert not scene.same({"id": {"$exists": True}, "n": 1}, {"n": 1})
    assert not scene.same({"id": {"$exists": True}}, {"id": "r-7", "n": 1})


# -- raises --------------------


# -- checks that check nothing, and keys given twice --------------------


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


def test_every_json_file_of_the_repository_has_unique_keys():
    from pathlib import Path

    files = [f for f in (Path(__file__).resolve().parents[1] / "examples").rglob("*.json")]
    assert len(files) > 50
    for f in files:
        spec.read_file(f)


