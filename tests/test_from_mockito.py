"""Learned from Mockito: a function as a check (argThat), a stub of the test before those of a file (the last
stubbing wins), what was sent in the report of a failed test (printInvocations), the same request sent twice
(verifyNoMoreInteractions, as a note)."""

import json

import boto3
import pytest
import requests
from botocore.exceptions import ClientError

from mockkit import Kit, MockError
from mockkit.calllog import SHOWN, Call, sent, transcript
from mockkit.weak import SENDS

R = "us-east-1"
Q = "https://sqs.us-east-1.amazonaws.com/123456789012/q"


def table():
    return boto3.resource("dynamodb", region_name=R).Table("t")


def send(body, **more):
    return boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody=body, **more)


# -- a function as a check -------------------------------------------------------------------------------------------


def test_a_function_looks_at_one_value_of_an_http_request():
    with Kit() as kit:
        kit.stub(
            "POST /pay",
            {"json": {"cents": lambda c: c > 0}, "headers": {"x-id": lambda v: v.startswith("r-")}},
            {"ok": 1},
        )
        assert requests.post(kit.url + "/pay", json={"cents": 5}, headers={"X-Id": "r-1"}, timeout=5).json() == {
            "ok": 1
        }
        assert requests.post(kit.url + "/pay", json={"cents": 0}, headers={"X-Id": "r-1"}, timeout=5).status_code == 501
        assert "match.json.cents: lambda (test_from_mockito.py:" in kit.causes()
        assert "says no to 0" in kit.causes()
        kit.http.unmatched.clear()


def test_a_function_gets_plain_dynamodb_values_and_the_typed_form_with_plain_false():
    got = []

    def keep(v):
        got.append(v)
        return True

    with Kit() as kit:
        kit.stub("dynamodb.PutItem", {"Item": {"qty": keep, "tags": keep, "deep": {"a": [keep]}}}, {})
        table().put_item(Item={"qty": 3, "tags": {"x"}, "deep": {"a": ["y"]}})
        kit.stub("dynamodb.DeleteItem", {"Key": {"pk": keep}}, {}, plain=False)
        table().delete_item(Key={"pk": "a"})
        kit.stub("dynamodb.GetItem", {"Key": keep}, {})
        table().get_item(Key={"pk": "b"})
    assert got == [3, {"x"}, "y", {"S": "a"}, {"pk": "b"}]


@pytest.mark.parametrize("items", [["a", "b"], {"a", "b"}, [1, 2], {1, 2}])
def test_functions_inside_unordered_meet_lists_and_sets(items):
    with Kit() as kit:
        kit.stub("dynamodb.PutItem", {"Item": {"v": {"$unordered": [lambda v: v in ("b", 2), lambda v: True]}}}, {})
        table().put_item(Item={"v": items})


def test_a_function_inside_json_text():
    with Kit() as kit:
        kit.stub("sqs.SendMessage", {"MessageBody": {"$json": {"n": lambda n: n % 2 == 0}}}, {"MessageId": "m"})
        send('{"n": 2}')
        for body in ('{"n": 3}', "no json", "{}"):
            with kit.expect_no_stub(), pytest.raises(MockError):
                send(body)
        kit.stub("sqs.SendMessage", {"MessageBody": {"$json": lambda whole: whole == [1]}}, {"MessageId": "m"})
        send("[1]")
        with kit.expect_no_stub(), pytest.raises(MockError, match="not JSON"):
            send("no json")


def test_a_failed_assert_in_the_function_is_a_no_with_its_reason():
    def is_paid(order):
        assert order["status"] == "paid", "only paid orders are shipped"
        return True

    with Kit() as kit:
        kit.stub("sqs.SendMessage", {"MessageBody": {"$json": is_paid}}, {"MessageId": "m"})
        send('{"status": "paid"}')
        with (
            kit.expect_no_stub(),
            pytest.raises(MockError, match=r"is_paid \(test_from_.*only paid orders are shipped"),
        ):
            send('{"status": "open"}')


@pytest.mark.parametrize(
    ("fn", "why"),
    [
        (lambda v: v["x"], "raised TypeError"),
        (lambda v: None, "must return True or False, not None"),
        (lambda v: v, "must return True or False, not 'a'"),
    ],
)
def test_a_wrong_function_is_an_error_and_not_a_no(fn, why):
    """As a "no" it would let `times=0` pass, and another stub answer."""
    with pytest.raises(MockError, match="match function lambda"), Kit() as kit:
        kit.stub("sqs.SendMessage", {"MessageBody": fn}, {"MessageId": "m"})
        kit.stub("sqs.SendMessage", {}, {"MessageId": "other"}, lenient=True)
        with pytest.raises(MockError, match=why):  # code that catches everything does not hide it: see the outer one
            send("a")
    with Kit() as kit:
        kit.stub("sqs.SendMessage", {}, {"MessageId": "m"})
        send("a")
        with pytest.raises(MockError, match=why):
            kit.verify("sqs.SendMessage", times=0, match={"MessageBody": fn})


def test_a_wrong_function_for_http_fails_the_test_too():
    with pytest.raises(BaseException, match="must return True or False"), Kit() as kit:
        kit.stub("POST /pay", {"json": {"a": lambda v: None}}, {})
        assert requests.post(kit.url + "/pay", json={"a": 1}, timeout=5).status_code == 500


def test_verify_takes_functions():
    with Kit() as kit:
        kit.stub("sqs.SendMessage", {}, {"MessageId": "m"})
        send("a1"), send("b1"), send("b2")
        assert len(kit.verify("sqs.SendMessage", times=2, match={"MessageBody": lambda b: b[0] == "b"})) == 2
        kit.verify("sqs.SendMessage", times=0, match={"MessageBody": lambda b: b[0] == "c"})
        with pytest.raises(
            MockError, match=r"matching .*lambda \(test_from_mockito.py:\d+\)[\s\S]*#1: match.MessageBody"
        ):
            kit.verify("sqs.SendMessage", match={"MessageBody": lambda b: b[0] == "c"})


def test_the_function_gets_a_copy():
    with Kit() as kit:
        kit.stub("POST /x", {"json": lambda body: body.pop("a") == 1}, {})
        requests.post(kit.url + "/x", json={"a": 1}, timeout=5)
        assert kit.calls[0].request["json"] == {"a": 1}


@pytest.mark.parametrize(
    ("target", "match", "why"),
    [
        ("POST /x", lambda r: True, 'put it under its key: {"json": f}'),
        ("sqs.SendMessage", lambda r: True, "put it under its key"),
        ("POST /x", {"json_exact": {"a": lambda v: True}}, "`json_exact` takes no function"),
        ("POST /x", {"body_contains": lambda v: True}, "`body_contains` takes no function"),
        ("sqs.SendMessage", {"MessageBody": str}, "str is a type; write lambda v: isinstance"),
        ("sqs.SendMessage", {"MessageBody": {"$regex": lambda v: True}}, "`\\$regex` takes text"),
    ],
)
def test_a_function_where_it_cannot_work_is_refused(target, match, why):
    with pytest.raises(MockError, match=why):
        Kit().stub(target, match, {})
    with Kit() as kit, pytest.raises(MockError):
        kit.verify(target, times=0, match=match)


# -- a stub of the test comes first ----------------------------------------------------------------------------------

GET = {"service": "dynamodb", "operation": "GetItem", "plain": True}
FULL = {**GET, "match": {"Key": {"pk": "a"}}, "response": {"Item": {"qty": 12}}}


def qty(pk="a"):
    return table().get_item(Key={"pk": pk})["Item"]["qty"]


def with_file(tmp_path, **doc):
    tmp_path.joinpath("m.json").write_text(json.dumps(doc))
    return Kit("m.json", base=tmp_path, settle=0)


def test_a_stub_of_the_test_replaces_the_one_of_the_file(tmp_path):
    with with_file(tmp_path, aws=[FULL], http=[{"path": "/rate", "json": 1}]) as kit:
        kit.stub("dynamodb.GetItem", {"Key": {"pk": "a"}}, {"Item": {"qty": 0}})
        kit.stub("GET /rate", response=2)
        assert qty() == 0
        assert requests.get(kit.url + "/rate", timeout=5).json() == 2


def test_the_stubs_of_the_test_keep_their_order(tmp_path):
    with with_file(tmp_path, aws=[FULL]) as kit:
        kit.stub("dynamodb.GetItem", {}, {"Item": {"qty": 1}}, times=1)
        kit.stub("dynamodb.GetItem", {}, {"Item": {"qty": 2}}, times=1)
        assert [qty(), qty(), qty()] == [1, 2, 12]


def test_an_answer_stays_the_fallback(tmp_path):
    """A fixture often answers everything with one function, and a test puts one special case before it."""
    with with_file(tmp_path, aws=[FULL]) as kit:
        kit.answer("dynamodb.GetItem", lambda r: {"Item": {"qty": 1}}, plain=True)
        kit.stub("dynamodb.GetItem", {"Key": {"pk": "c"}}, {"Item": {"qty": 2}})
        assert [qty("a"), qty("b"), qty("c")] == [12, 1, 2]


def test_a_stub_of_the_file_that_was_not_replaced_is_still_missed(tmp_path):
    other = {**GET, "match": {"Key": {"pk": "b"}}, "response": {}}
    with pytest.raises(MockError) as e, with_file(tmp_path, aws=[FULL, other]) as kit:
        kit.stub("dynamodb.GetItem", {"Key": {"pk": "a"}}, {"Item": {"qty": 0}})
        qty()
    assert "unused stub m.json#aws[1]" in str(e.value) and "aws[0]" not in str(e.value)


@pytest.mark.parametrize("kind", ["aws", "http"])
def test_a_step_of_a_sequence_is_not_replaced_silently(tmp_path, kind):
    """The file says: one throttle, then the answer. Without the throttle the test no longer shows the retry."""
    throttle = {**GET, "times": 1, "error": {"code": "ThrottlingException"}}
    busy = {"path": "/rate", "status": 503, "times": 1}
    with pytest.raises(
        MockError, match=r"unused stub m.json#\w+\[0\] \(test_from_mockito.py:\d+: stub .* in its place"
    ):
        with with_file(tmp_path, aws=[throttle] if kind == "aws" else [], http=[busy] if kind == "http" else []) as kit:
            if kind == "aws":
                kit.stub("dynamodb.GetItem", {}, {"Item": {"qty": 0}})
                qty()
            else:
                kit.stub("GET /rate", response=2)
                requests.get(kit.url + "/rate", timeout=5)


def test_a_replaced_stub_needs_a_region_and_a_remembered_value_that_fit(tmp_path):
    far = {**FULL, "region": "eu-west-1"}
    waits = {**GET, "match": {"Key": {"pk": "${order}"}}, "response": {}}
    tells = {"service": "sqs", "operation": "SendMessage", "remember": {"order": "MessageBody"}, "lenient": True}
    with pytest.raises(MockError) as e, with_file(tmp_path, aws=[far, waits, {**tells, "response": {}}]) as kit:
        kit.stub("dynamodb.GetItem", {}, {"Item": {"qty": 0}})
        qty()
    assert "aws[0]" in str(e.value) and "aws[1]" in str(e.value) and "in its place" not in str(e.value)


def test_a_file_loaded_in_the_test_stays_behind(tmp_path):
    tmp_path.joinpath("late.json").write_text(json.dumps({"aws": [FULL]}))
    with Kit(base=tmp_path) as kit:
        kit.stub("dynamodb.GetItem", {}, {"Item": {"qty": 0}}, times=1)
        kit.load(tmp_path / "late.json")
        assert [qty(), qty()] == [0, 12]


# -- what was sent, in the report of a failed test --------------------------------------------------------------------

APP = """
import boto3, os, requests
def pay(cents, times=1, path="/v1/pay", **headers):
    for _ in range(times):
        r = requests.post(os.environ["PAY"] + path, json={"cents": cents}, headers=headers, timeout=5)
    return r.json()
def tell(text, times=1, **more):
    for _ in range(times):
        got = boto3.client("sqs", region_name="us-east-1").send_message(
            QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/q", MessageBody=text, **more)
    return got["MessageId"]
"""
SAID = "mockkit: what was sent"


@pytest.fixture
def run(pytester):
    def _run(body, *args, ini="", marker='env={"PAY": "{url}"}', head=""):
        pytester.makeini(f"[pytest]\nmockkit_offline = true\n{ini}\n")
        pytester.makepyfile(shop_app=APP)
        lines = "\n".join(f"    {line}" for line in body.splitlines())
        test = (
            f"import pytest, shop_app as app\n{head}\n@pytest.mark.mockkit({marker})\ndef test_x(mockkit):\n{lines}\n"
        )
        pytester.path.joinpath("test_it.py").write_text(test)
        out = pytester.runpytest("-p", "no:cacheprovider", *args)
        return out, out.stdout.str()

    return _run


STUBS = 'mockkit.stub("POST /v1/pay", {}, {"ok": 1})\nmockkit.stub("sqs.SendMessage", {}, {"MessageId": "m"})\n'


def test_a_failed_test_shows_what_was_sent(run):
    out, text = run(STUBS + 'app.pay(5)\nassert app.tell("hello") == "other"', "--show-capture=no")
    out.assert_outcomes(failed=1)
    assert f"{SAID} ---" in text
    assert '#1 POST /v1/pay {"cents": 5}\n   answered by test_it.py:5: stub POST /v1/pay' in text
    assert '"MessageBody": "hello"}\n   answered by test_it.py:6: stub sqs.SendMessage' in text


def test_a_test_that_passes_or_sent_nothing_shows_nothing(run):
    assert SAID not in run(STUBS + 'app.pay(5)\nassert app.tell("hello") == "m"')[1]
    out, text = run("assert 1 == 2")
    out.assert_outcomes(failed=1)
    assert SAID not in text


def http(seq=1, body=None, query=None, text="", target="POST /x"):
    return Call(seq, "http", target, {"json": body, "query": query or {}, "body": text}, stub="s", done=True)


def test_one_line_for_each_request():
    put = {"TableName": "t", "Item": {"pk": {"S": "a"}, "n": {"N": "3"}, "s": {"SS": ["b", "a"]}}}
    assert (
        sent(Call(1, "aws", "dynamodb.PutItem", put))
        == '{"TableName": "t", "Item": {"pk": "a", "n": 3, "s": ["a", "b"]}}'
    )
    assert sent(Call(1, "aws", "sqs.ListQueues", {})) == ""
    assert sent(http(query={"a": ["1", "2"]}, body=0)) == "?a=1&a=2 0"
    assert sent(http(text="line 1\n  line 2")) == "line 1 line 2"
    assert sent(http(body="x" * 400)).endswith("... (400 characters)")
    assert sent(Call(1, "mysql", "SELECT 1", {"sql": "SELECT 1"})) == ""


def test_secrets_are_not_printed():
    """The report of a failed test is read in public CI logs."""
    shown = sent(
        http(body={"password": "p1", "deep": [{"api_key": "p2"}], "note": "Bearer abcdefgh1"}, query={"token": "p3"})
    )
    assert shown == '?token=*** {"password": "***", "deep": [{"api_key": "***"}], "note": "***"}'
    assert sent(http(text="user=a&password=p4")) == "***"
    assert "p5" not in sent(Call(1, "aws", "sqs.SendMessage", {"MessageBody": '{"secret": "p5"}'}))


def test_a_long_list_keeps_its_ends():
    lines = transcript([http(n) for n in range(1, SHOWN + 31)])
    assert "   ... 30 more ..." in lines
    assert (
        "#5 " in lines and "#6 " not in lines and "#35 " not in lines and "#36 " in lines and f"#{SHOWN + 30} " in lines
    )
    assert "more" not in transcript([http(n) for n in range(1, SHOWN + 1)])


def test_who_answered():
    lost, open_ = http(2), http(3)
    lost.stub, open_.done = None, False
    assert transcript([lost, open_]) == "#2 POST /x\n   no stub answered\n#3 POST /x\n   still being answered"


def test_a_recording_is_not_shown(run, monkeypatch):
    """It talks to AWS: what it sent does not belong in a log."""
    monkeypatch.setenv("MOCKKIT_ALLOW_RECORD", "1")  # refused when CI is set; the call itself stops in conftest.py
    _, text = run(
        'try:\n    app.tell("private")\nexcept Exception:\n    pass\nassert False',
        "--mockkit-record",
        marker='"r.json"',
    )
    assert SAID not in text and "1 failed" in text


# -- the same request sent twice --------------------------------------------------------------------------------------


def test_a_request_sent_twice_is_noted(run):
    out, text = run(STUBS + 'app.pay(5, times=2)\nassert app.tell("a", times=3) == "m"', ini="mockkit_weak = fail")
    out.assert_outcomes(passed=1)
    assert out.ret == 0
    assert (
        'test_it.py::test_x: sent twice: POST /v1/pay {"cents": 5} (#1, #2). If this is right, say so: '
        'mockkit.verify("POST /v1/pay", times=2)' in text
    )
    assert "sent 3 times: sqs.SendMessage" in text and "times=3)" in text


def test_the_line_to_paste_is_right_when_there_are_other_calls(run):
    sends = "app.pay(5, times=2)\napp.pay(6)\nassert app.tell('a') == 'm'\n"
    _, text = run(STUBS + sends)
    assert "sent twice" in text and 'mockkit.verify("POST /v1/pay", times=3)' in text
    _, text = run(STUBS + sends + 'mockkit.verify("POST /v1/pay", times=3)')
    assert "1 passed" in text and "sent twice" not in text


NOT_TWICE = {
    "another body": "app.pay(5)\napp.pay(6)",
    "verify said so": 'app.pay(5, times=2)\nmockkit.verify("POST /v1/pay", times=2)',
    "the test reads the calls": "app.pay(5, times=2)\nassert len(mockkit.calls) == 2",
    "the test reads them in another way": 'app.pay(5, times=2)\nassert len(getattr(mockkit, "calls")) == 2',
    "the test reads those of the server": "app.pay(5, times=2)\nassert len(mockkit.http.calls) == 2",
    "a search": 'mockkit.stub("POST /v1/search", {}, {"ok": 1})\napp.pay(5, times=2, path="/v1/search")',
    "an idempotency key": 'app.pay(5, times=2, **{"Idempotency-Key": "k"})',
    "a deduplication id": 'app.tell("a", times=2, MessageDeduplicationId="1", MessageGroupId="g")',
}


@pytest.mark.parametrize("body", NOT_TWICE.values(), ids=NOT_TWICE.keys())
def test_what_is_no_mistake_is_not_noted(run, body):
    out, text = run(STUBS.replace("})\n", "}, lenient=True)\n") + body + "\nassert True")
    out.assert_outcomes(passed=1)
    assert "sent twice" not in text


NOT_COUNTED = {
    "times in the stub": 'mockkit.stub("POST /v1/pay", {}, {}, times=2)\napp.pay(5, times=2)',
    "two stubs": """mockkit.stub("POST /v1/pay", {}, {}, times=1)
mockkit.stub("POST /v1/pay", {}, {})
app.pay(5, times=2)""",
    "a retry after an error": 'mockkit.stub("POST /v1/pay", {}, {}, status=503)\napp.pay(5, times=2)',
    "an answer function": 'mockkit.answer("sqs.SendMessage", lambda r: {"MessageId": "m"})\napp.tell("a", times=2)',
}


@pytest.mark.parametrize("body", NOT_COUNTED.values(), ids=NOT_COUNTED.keys())
def test_a_repetition_that_the_stub_expects_is_not_noted(run, body):
    out, text = run(body + "\nassert True")
    out.assert_outcomes(passed=1)
    assert "sent twice" not in text


def test_off_means_off(run):
    twice = STUBS.replace("})\n", "}, lenient=True)\n") + "app.pay(5, times=2)\nassert True"
    for ini, marker in (("mockkit_weak = off", ""), ("", ', weak="off"'), ("", ', weather="rough"')):
        out, text = run(twice, ini=ini, marker='env={"PAY": "{url}"}' + marker)
        out.assert_outcomes(passed=1)
        assert "sent twice" not in text, marker


@pytest.mark.parametrize(
    ("op", "harm"),
    [
        *[(op, True) for op in ("SendMessage", "Publish", "PutEvents", "PutRecord", "PutRecords", "PutRecordBatch")],
        *[(op, True) for op in ("RunTask", "CreateTopic", "StartExecution", "StartJobRun", "SubmitJob")],
        *[(op, False) for op in ("GetItem", "PutItem", "PutObject", "StartQueryExecution", "SendTaskHeartbeat")],
        *[(op, False) for op in ("PutEventSelectors", "StartExecutionX", "Invoke", "Query")],
    ],
)
def test_which_aws_calls_do_their_work_again(op, harm):
    assert (SENDS.match(op) is not None) is harm


def test_an_error_answer_reaches_the_code_as_before():
    with Kit() as kit:
        kit.stub("sqs.SendMessage", {"MessageBody": lambda b: b == "a"}, error="QueueDoesNotExist")
        with pytest.raises(ClientError):
            send("a")
