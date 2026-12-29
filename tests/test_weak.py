"""0.11 (`mockkit_weak`): a test that checks nothing fails, and a run of all tests fails when none of them looks at a
request. The good tests here matter as much as the bad ones: what cannot be told for sure must pass."""

import json

import pytest
import requests  # noqa: F401 - loaded now: pytester forgets modules first imported inside a run, and loads them twice

from mockkit.weak import Seen, unseen

APP = """
import json, os
import boto3, requests
R = "us-east-1"
Q = "https://sqs.us-east-1.amazonaws.com/123456789012/refunds"
def send(body, queue=Q):
    return boto3.client("sqs", region_name=R).send_message(QueueUrl=queue, MessageBody=body)["MessageId"]
def stock(sku, table="stock"):
    if not sku:
        raise ValueError("no sku")
    client = boto3.client("dynamodb", region_name=R)
    return client.get_item(TableName=table, Key={"pk": {"S": sku}})["Item"]["qty"]["N"]
def queues():
    return boto3.client("sqs", region_name=R).list_queues().get("QueueUrls", [])
def refund(amount):
    return requests.post(os.environ["PAY"] + "/v1/refunds", json={"amount": amount}, timeout=5).status_code
def form():
    return requests.post(os.environ["PAY"] + "/form", data="a=1", timeout=5).status_code
def cancel():
    return requests.post(os.environ["PAY"] + "/v1/refunds/r-1/cancel", timeout=5).status_code
def search(q):
    return requests.post(os.environ["PAY"] + "/items/_search", json={"q": q}, timeout=5).json()
"""
SEND = {"service": "sqs", "operation": "SendMessage", "response": {"MessageId": "m-1"}}
GET = {"service": "dynamodb", "operation": "GetItem", "response": {"Item": {"qty": {"N": "12"}}}}
LIST = {"service": "sqs", "operation": "ListQueues", "response": {"QueueUrls": ["q"]}}
REFUND = {"method": "POST", "path": "/v1/refunds", "json": {}}
MARK = '@pytest.mark.mockkit("m.json", env={"PAY": "{url}"})'
WEAK = '@m\ndef test_x():\n    assert weak_app.send("garbage") == "m-1"\n'
EMPTY = "@m\ndef test_x():\n    weak_app.queues()\n"


@pytest.fixture
def run(pytester):
    """run(test source, stubs) -> the result of a pytest run with that test, its mock file and weak_app.py. `@m` is the
    marker that names the mock file."""

    def _run(test, *stubs, ini="", conftest="", files=None, args=()):
        pytester.makeini(f"[pytest]\nmockkit_offline = true\n{ini}\n")
        pytester.makepyfile(weak_app=APP, **(files or {}))
        if conftest:
            pytester.makeconftest(conftest)
        doc = {"aws": [s for s in stubs if "service" in s], "http": [s for s in stubs if "path" in s]}
        pytester.path.joinpath("m.json").write_text(json.dumps(doc))
        source = "import pytest\nimport weak_app\n" + test.replace("@m\n", MARK + "\n")
        pytester.path.joinpath("test_it.py").write_text(source)
        return pytester.runpytest("-p", "no:cacheprovider", *args)

    return _run


def empty(result):
    """The test checks nothing. Its body passed; the check comes at its end, like "unused stub"."""
    result.assert_outcomes(passed=1, errors=1)
    text = result.stdout.str()
    assert "weak test: this test checks nothing" in text
    return text


def blind(result, passed=1):
    """Every test passed, and the run fails: no test looks at a request."""
    result.assert_outcomes(passed=passed)
    text = result.stdout.str()
    assert result.ret == 1 and "mockkit: requests no test looks at" in text, text
    return text


def good(result, passed=1):
    result.assert_outcomes(passed=passed)
    assert result.ret == 0 and "no test looks at" not in result.stdout.str(), result.stdout.str()


# -- the three bad tests this started from ---------------------------------------------------------------------------
def test_garbage_to_the_wrong_queue_with_a_stub_that_takes_anything(run):
    text = blind(run('@m\ndef test_x():\n    assert weak_app.send("garbage", weak_app.Q + "-wrong") == "m-1"\n', SEND))
    assert "\nsqs.SendMessage\n  test_it.py::test_x: m.json#aws[0]\n" in text
    assert '"match": {"QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/refunds-wrong"' in text


def test_a_test_that_checks_nothing(run):
    text = empty(run('@m\ndef test_x():\n    weak_app.stock("kettle")\n', GET))
    assert "stubs answered dynamodb.GetItem, and no assert, verify or match looks at anything" in text


def test_a_test_that_only_sees_the_answer_of_its_own_stub(run):
    text = blind(run('@m\ndef test_x():\n    assert weak_app.stock("wrong", "wrong-table") == "12"\n', GET))
    assert '"match": {"TableName": "wrong-table", "Key": {"pk": "wrong"}}' in text


# -- HTTP ------------------------------------------------------------------------------------------------------------
def test_a_post_whose_body_nobody_looks_at(run):
    text = blind(run("@m\ndef test_x():\n    assert weak_app.refund(-1) == 200\n", REFUND))
    assert "\nPOST /v1/refunds\n" in text and '"match": {"json": {"amount": -1}}' in text


def test_a_body_that_is_not_json_gets_a_place_to_fill_in(run):
    stub = {"method": "POST", "path": "/form"}
    assert '"match": {"body_contains": "..."}' in blind(
        run("@m\ndef test_x():\n    assert weak_app.form() == 200\n", stub)
    )


@pytest.mark.parametrize(
    ("check", "stub"),
    [
        ("cancel() == 200", {"method": "POST", "path": "/v1/refunds/r-1/cancel"}),
        ("search('x') == {}", {"method": "POST", "path": "/items/_search", "json": {}}),
        ("refund(1) == 503", {"method": "POST", "path": "/v1/refunds", "status": 503}),
        ("refund(1) == 200", {**REFUND, "match": {"json": {"amount": 1}}}),
        ("refund(1) == 200", {**REFUND, "match": {}}),
    ],
    ids=["no body: the path says it", "a search", "an error", "match", "any on purpose"],
)
def test_http_calls_that_are_fine(run, check, stub):
    good(run(f"@m\ndef test_x():\n    assert weak_app.{check}\n", stub))


# -- something looks at the request ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "check",
    [
        'mockkit.verify("sqs.SendMessage", match={"MessageBody": "x"})',
        'assert mockkit.verify("sqs.SendMessage")[0].request["MessageBody"] == "x"',
        'assert mockkit.calls[0].request["MessageBody"] == "x"',
        'assert mockkit.aws.calls[0]["params"]["MessageBody"] == "x"',
    ],
)
def test_the_test_looks_at_the_request_itself(run, check):
    good(run(f'@m\ndef test_x(mockkit):\n    weak_app.send("x")\n    {check}\n', SEND))


@pytest.mark.parametrize("more", [{"match": {"MessageBody": "x"}}, {"match": {}}, {"remember": {"b": "MessageBody"}}])
def test_the_stub_says_what_it_takes(run, more):
    good(run('@m\ndef test_x():\n    assert weak_app.send("x") == "m-1"\n', {**SEND, **more}))


def test_an_error_stub_needs_no_match(run):
    stub = {"service": "sqs", "operation": "SendMessage", "error": {"code": "QueueDoesNotExist"}}
    test = (
        '@m\ndef test_x():\n    with pytest.raises(Exception, match="NonExistentQueue"):\n        weak_app.send("x")\n'
    )
    good(run(test, stub))


def test_an_answer_function_sees_the_request(run):
    test = """
def test_x(mockkit):
    mockkit.answer("sqs.SendMessage", lambda r: {"MessageId": r["MessageBody"]})
    assert weak_app.send("x") == "x"
"""
    good(run(test))


def test_a_call_without_input_has_nothing_to_look_at(run):
    good(run('@m\ndef test_x():\n    assert weak_app.queues() == ["q"]\n', LIST))


def test_a_message_that_goes_on_to_a_function_is_looked_at_by_it(run):
    test = """
def test_x(story, mockkit):
    got = []
    mockkit.stub("sqs.SendMessage", None, {"MessageId": "m-1"})
    story.on("sqs:refunds", "the refund is kept", lambda event, context=None: got.append(event))
    story.when("a refund is sent", weak_app.send, "x")
    with story.then("it arrives"):
        assert len(got) == 1
"""
    good(run(test))


# -- one look in the whole run is enough -----------------------------------------------------------------------------
TWO = """
@pytest.mark.mockkit(env={"PAY": "{url}"})
def test_what_is_sent(mockkit):
    mockkit.stub("POST /v1/refunds", {"json": {"amount": 7}}, {})
    assert weak_app.refund(7) == 200
@pytest.mark.mockkit(env={"PAY": "{url}"})
def test_what_an_answer_means(mockkit):
    mockkit.stub("POST /v1/refunds", response={}, status=202)
    assert weak_app.refund(7) == 202
"""


def test_a_test_may_leave_a_request_alone_that_another_test_looks_at(run):
    good(run(TWO), passed=2)


def test_what_moto_did_counts_as_looked_at(run):
    """The state is there to be asserted; the stub in the other test plays one odd answer."""
    test = """
import boto3
def make():
    return boto3.client("sqs", region_name="us-east-1").create_queue(QueueName="q")["QueueUrl"]
@pytest.mark.mockkit(moto=["sqs"])
def test_state():
    assert make().endswith("/q")
def test_odd(mockkit):
    mockkit.stub("sqs.CreateQueue", response={"QueueUrl": "u"})
    assert make() == "u"
"""
    good(run(test), passed=2)


def test_a_route_is_said_once_with_the_number_of_places(run):
    test = """
@pytest.mark.mockkit(env={"PAY": "{url}"})
@pytest.mark.parametrize("n", [1, 2, 3])
def test_x(mockkit, n):
    mockkit.stub("POST /v1/refunds", response={})
    assert weak_app.refund(n) == 200
"""
    text = blind(run(test), passed=3)
    assert text.count("\nPOST /v1/refunds\n") == 1 and "\n  and 2 more\n" in text


def test_paths_with_an_id_are_one_route():
    looked = Seen([], ["POST /v1/refunds/{ref}/cancel"])
    cancel = Seen([("POST /v1/refunds/r.1/cancel", "m.json#http[0]", "")], [])
    undo = Seen([("POST /v1/refunds/r.1/undo", "m.json#http[1]", "")], [])
    assert unseen({"a": looked, "b": cancel}) == []
    assert unseen({"a": looked, "b": undo})[0] == "POST /v1/refunds/r.1/undo"


# -- only a run of all tests can say that none looks -----------------------------------------------------------------
@pytest.mark.parametrize(
    "args", [["-k", "means"], ["test_it.py"], ["test_it.py::test_what_an_answer_means"], ["--ignore=other"]]
)
def test_a_part_of_the_tests_is_not_judged(run, args):
    result = run(WEAK.replace("test_x", "test_what_an_answer_means"), SEND, args=args)
    good(result)


def test_nor_is_a_run_with_a_failed_test(run):
    result = run(WEAK + "def test_y():\n    assert False\n", SEND)
    result.assert_outcomes(passed=1, failed=1)
    assert "no test looks at" not in result.stdout.str()


def project(pytester, folder, testpaths=""):
    pytester.makeini(f"[pytest]\nmockkit_offline = true\n{testpaths}\n")
    at = pytester.path / folder
    at.mkdir(parents=True)
    at.joinpath("weak_app.py").write_text(APP)
    at.joinpath("m.json").write_text(json.dumps({"aws": [SEND]}))
    at.joinpath("test_it.py").write_text("import pytest\nimport weak_app\n" + WEAK.replace("@m", MARK))


@pytest.mark.parametrize("args", [["tests"], ["."], []])
@pytest.mark.parametrize("testpaths", ["", "testpaths = tests"])
def test_the_usual_ways_to_run_everything_are_judged(pytester, args, testpaths):
    project(pytester, "tests", testpaths)
    assert "sqs.SendMessage" in blind(pytester.runpytest(*args))


@pytest.mark.parametrize("testpaths", ["", "testpaths = tests"])
def test_a_folder_inside_the_tests_is_a_part(pytester, testpaths):
    project(pytester, "tests/unit", testpaths)
    good(pytester.runpytest("tests/unit"))


@pytest.mark.parametrize("looks", [True, False])
def test_the_parallel_workers_of_xdist_are_seen_together(pytester, looks):
    pytester.makeini("[pytest]\nmockkit_offline = true\n")
    pytester.makepyfile(weak_app=APP)
    for name, more in (("one", {}), ("two", {"match": {"MessageBody": "garbage"}} if looks else {})):
        pytester.path.joinpath(f"{name}.json").write_text(json.dumps({"aws": [{**SEND, **more}]}))
        test = WEAK.replace("@m", MARK.replace("m.json", f"{name}.json"))
        pytester.path.joinpath(f"test_{name}.py").write_text("import pytest\nimport weak_app\n" + test)
    result = pytester.runpytest_subprocess("-n", "2")
    (good if looks else blind)(result, passed=2)


# -- does the test check anything? -----------------------------------------------------------------------------------
HELPERS = """
def look(x):
    assert x
class Page:
    def __init__(self, x):
        self.x = x
    def opened(self):
        assert self.x
"""
PAGE = "import pytest\n@pytest.fixture\ndef page():\n    def look(x):\n        assert x\n    return look\n"


@pytest.mark.parametrize(
    "test",
    [
        "@m\ndef test_x():\n    with pytest.raises(IndexError):\n        weak_app.queues()[5]\n",
        "def look(x):\n    assert x\n@m\ndef test_x():\n    look(weak_app.queues())\n",
        "def look(x):\n    if not x:\n        raise RuntimeError\n@m\ndef test_x():\n    look(weak_app.queues())\n",
        "import helpers\n@m\ndef test_x():\n    helpers.look(weak_app.queues())\n",
        "from helpers import Page\n@m\ndef test_x():\n    Page(weak_app.queues()).opened()\n",
        "@m\ndef test_x(page):\n    page(weak_app.queues())\n",
        "class TestX:\n    def look(self, x):\n        assert x\n    @m\n    def test_x(self):\n"
        "        self.look(weak_app.queues())\n",
        "@m\ndef test_x(mockkit):\n    weak_app.queues()\n    mockkit.verify('sqs.ListQueues')\n",
        "@m\ndef test_x():\n    if not weak_app.queues():\n        raise RuntimeError('no queues')\n",
        "from unittest import mock\n@m\ndef test_x():\n    f = mock.Mock()\n    f(weak_app.queues())\n"
        "    f.assert_called_once_with(['q'])\n",
    ],
    ids=["raises", "helper", "helper that raises", "module", "class", "fixture", "method", "verify", "raise", "mock"],
)
def test_checks_in_every_place_are_seen(run, test):
    good(run(test, LIST, files={"helpers": HELPERS}, conftest=PAGE))


@pytest.mark.parametrize(
    "test",
    [
        EMPTY,
        "@m\ndef test_x():\n    print(weak_app.queues())\n",
        "def look(x):\n    return x\n@m\ndef test_x():\n    look(weak_app.queues())\n",
    ],
)
def test_a_test_without_any_check_is_seen(run, test):
    """What an autouse fixture asserts before the test says nothing about it."""
    conftest = "import pytest\n@pytest.fixture(autouse=True)\ndef ready():\n    assert True\n    yield\n"
    empty(run(test, LIST, conftest=conftest))


def test_an_assert_in_the_test_next_to_it_does_not_count(run):
    other = "    def test_y(self):\n        assert True\n"
    test = "class TestX:\n    @m\n    def test_x(self):\n        weak_app.queues()\n" + other
    result = run(test, LIST)
    result.assert_outcomes(passed=2, errors=1)


def test_an_autouse_fixture_that_checks_at_the_end_counts(run):
    good(
        run(
            EMPTY,
            LIST,
            conftest="import pytest\n@pytest.fixture(autouse=True)\ndef end():\n    yield\n    assert True\n",
        )
    )


def test_a_matched_stub_is_a_check_of_its_own(run):
    """No assert, but the request is compared: a wrong key fails."""
    good(run('@m\ndef test_x():\n    weak_app.stock("a")\n', {**GET, "match": {"Key": {"pk": {"S": "a"}}}}))


def test_an_error_that_the_code_lives_with_needs_no_assert(run):
    """`cancel()` must not raise for a 404: that the test ends is the check."""
    stub = {"method": "POST", "path": "/v1/refunds/r-1/cancel", "status": 404}
    good(run("@m\ndef test_x():\n    weak_app.cancel()\n", stub))


def test_expect_in_the_mock_file_is_a_check(run, pytester):
    run(EMPTY, LIST)
    doc = {"aws": [LIST], "expect": {"calls": {"sqs.ListQueues": 1}}}
    pytester.path.joinpath("m.json").write_text(json.dumps(doc))
    good(pytester.runpytest())


def test_a_test_whose_mocks_answered_nothing_is_not_judged(run):
    good(run("def test_x(mockkit):\n    pass\n"))


# -- the settings ----------------------------------------------------------------------------------------------------
def test_note_prints_it_and_the_run_passes(run):
    result = run(WEAK, SEND, ini="mockkit_weak = note")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*mockkit: requests no test looks at*", "sqs.SendMessage"])
    assert "The run fails" not in result.stdout.str()


def test_a_test_that_checks_nothing_as_a_note(run):
    result = run(EMPTY, LIST, ini="mockkit_weak = note")
    good(result)
    result.stdout.fnmatch_lines(["*mockkit notes*", "*test_it.py::test_x: weak test: this test checks nothing*"])


@pytest.mark.parametrize(("test", "stub"), [(WEAK, SEND), (EMPTY, LIST)])
def test_off_for_all_and_for_one_test(run, test, stub):
    good(run(test, stub, ini="mockkit_weak = off"))
    good(run(test.replace("@m\n", '@pytest.mark.mockkit("m.json", weak="off")\n'), stub))
    good(run(test.replace("@m\n", '@pytest.mark.mockkit("m.json", strict=False)\n'), stub))


def test_the_marker_can_switch_it_on(run):
    empty(run(EMPTY.replace("@m\n", '@pytest.mark.mockkit("m.json", weak="fail")\n'), LIST, ini="mockkit_weak = off"))


def test_an_unknown_word_is_refused(run):
    result = run(WEAK, SEND, ini="mockkit_weak = no")
    result.stderr.fnmatch_lines(["*ini mockkit_weak: 'no' is not one of fail, note, off*"])
    result = run(WEAK.replace("@m\n", '@pytest.mark.mockkit("m.json", weak="no")\n'), SEND)
    result.stdout.fnmatch_lines(["*'no' is not one of fail, note, off*"])


def test_a_failed_test_keeps_its_own_failure(run):
    result = run(EMPTY + "    1 / 0\n", LIST)
    result.assert_outcomes(failed=1)
    assert "weak test" not in result.stdout.str()


def test_an_unused_stub_is_said_first(run):
    result = run(EMPTY, LIST, GET)
    assert "unused stub" in result.stdout.str() and "weak test" not in result.stdout.str()


@pytest.mark.parametrize("ini", ["", "mockkit_weak = note", "mockkit_weak = off"])
def test_a_case_in_json(pytester, ini):
    pytester.makeini(f"[pytest]\nmockkit_offline = true\n{ini}\n")
    pytester.makepyfile(weak_app=APP)
    pytester.path.joinpath("m.json").write_text(json.dumps({"aws": [SEND]}))
    case = {"name": "one", "input": ["garbage"], "mocks": "m.json", "output": "m-1"}
    doc = {"call": "weak_app:send", "path": ["."], "cases": [case]}
    pytester.path.joinpath("a.cases.json").write_text(json.dumps(doc))
    result = pytester.runpytest()
    result.assert_outcomes(passed=1)
    assert result.ret == (0 if ini else 1)
    assert ("no test looks at" in result.stdout.str()) == ("off" not in ini)
