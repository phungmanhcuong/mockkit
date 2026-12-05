"""0.7: less to do at the start and end of a test. The mock file found by the test's name, `mockkit_auto`, and
`env` / `resources` / `expect` in the mock file."""

import json
import os

import boto3
import pytest

from mockkit import Kit, MockError

APP = """
import json, os, boto3

def ship(order_id):
    table = boto3.resource("dynamodb").Table(os.environ["ORDERS_TABLE"])
    order = table.get_item(Key={"pk": order_id})["Item"]
    if order["status"] != "paid":
        return "skipped"
    s3 = boto3.client("s3")
    label = s3.get_object(Bucket=os.environ["LABELS_BUCKET"], Key=f"{order_id}.txt")["Body"].read().decode()
    body = json.dumps({"id": order_id, "label": label})
    boto3.client("sqs").send_message(QueueUrl=os.environ["SHIP_QUEUE"], MessageBody=body)
    table.update_item(Key={"pk": order_id}, UpdateExpression="SET #s = :s",
                      ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "shipping"})
    return "queued"

def queues():
    return boto3.client("sqs").list_queues().get("QueueUrls", [])
"""
SHIP = {
    "env": {"ORDERS_TABLE": "orders", "LABELS_BUCKET": "labels", "SHIP_QUEUE": "{queue.ship}"},
    "resources": {
        "tables": {"orders": [{"pk": "o-1", "status": "paid"}]},
        "queues": ["ship"],
        "buckets": {"labels": {"o-1.txt": "LBL-1"}},
    },
    "expect": {
        "queues": {"ship": [{"id": "o-1", "label": "LBL-1"}]},
        "tables": {"orders": [{"pk": "o-1", "status": "shipping"}]},
    },
}
LIST = {"aws": [{"service": "sqs", "operation": "ListQueues", "response": {"QueueUrls": ["u"]}}]}
TEST = "import app\n\ndef test_ship():\n    assert app.ship('o-1') == 'queued'\n"


@pytest.fixture
def proj(pytester, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    pytester.makepyfile(app=APP)

    def run(test, files=None, ini="mockkit_offline = true\nmockkit_auto = true", args=(), name="test_orders"):
        pytester.makeini("[pytest]\n" + ini + "\n")
        pytester.makepyfile(**{name: test})
        for path, doc in (files or {}).items():
            f = pytester.path / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-q", *args)

    return run


def text(res):
    return res.stdout.str() + res.stderr.str()


# -- the file is found by the test's name ------------------------------------------------------------------
def test_no_marker_no_path_no_setup_lines(proj):
    res = proj(TEST, {"mocks/test_orders/test_ship.json": SHIP})
    res.assert_outcomes(passed=1)


def test_a_bare_marker_finds_the_file_without_the_ini_switch(proj):
    test = "import app, pytest\n\n@pytest.mark.mockkit\ndef test_list():\n    assert app.queues() == ['u']\n"
    proj(test, {"mocks/test_orders/test_list.json": LIST}, ini="mockkit_offline = true").assert_outcomes(passed=1)


def test_without_the_switch_an_unmarked_test_is_left_alone(proj):
    res = proj("def test_plain():\n    import os\n    assert 'ORDERS_TABLE' not in os.environ\n", ini="")
    res.assert_outcomes(passed=1)


def test_a_method_and_a_parametrized_test(proj):
    test = """
import app, pytest

class TestQueues:
    def test_list(self):
        assert app.queues() == ["u"]

@pytest.mark.parametrize("n", [1, 2])
def test_list(n):
    assert app.queues() == ["v"]
"""
    other = json.loads(json.dumps(LIST).replace('"u"', '"v"'))
    files = {"mocks/test_orders/TestQueues__test_list.json": LIST, "mocks/test_orders/test_list.json": other}
    proj(test, files).assert_outcomes(passed=3)


def test_a_file_named_in_the_marker_still_wins(proj):
    test = "import app, pytest\n\n@pytest.mark.mockkit('mocks/shared.json')\n"
    test += "def test_x():\n    assert app.queues() == ['u']\n"
    proj(test, {"mocks/shared.json": LIST}).assert_outcomes(passed=1)


def test_auto_with_no_file_means_no_stubs_so_an_aws_call_fails(proj):
    res = proj("import app\n\ndef test_x():\n    app.queues()\n\ndef test_plain():\n    assert 1 + 1 == 2\n")
    res.assert_outcomes(passed=1, failed=1)
    assert "no stub for sqs.ListQueues" in text(res)


@pytest.mark.parametrize("wrong", ["test_shpi.json", "test_ship .json", "Test_ship.json"])
def test_a_file_no_test_uses_is_an_error_not_a_silent_skip(proj, wrong):
    """A misspelled file name would otherwise run the test with no stubs and no end checks."""
    if wrong.lower() == "test_ship.json" and os.path.exists(__file__.upper()):
        pytest.skip("this file system ignores case: the file is found")
    res = proj("def test_ship():\n    pass\n", {f"mocks/test_orders/{wrong}": SHIP})
    res.assert_outcomes(errors=1)
    assert f"no test in test_orders.py uses ['{wrong}']" in text(res) and "test_ship.json" in text(res)


def test_the_orphan_check_counts_marker_files_and_is_off_when_tests_are_picked(proj):
    test = """
import app, pytest

@pytest.mark.mockkit("mocks/test_orders/shared.json")
def test_a():
    assert app.queues() == ["u"]

def test_b():
    pass
"""
    files = {"mocks/test_orders/shared.json": LIST}
    proj(test, files).assert_outcomes(passed=2)
    files["mocks/test_orders/test_gone.json"] = LIST
    assert "test_gone.json" in text(proj(test, files))
    proj(test, files, args=("-k", "test_b")).assert_outcomes(passed=1, deselected=1)
    proj(test, files, args=("test_orders.py::test_b",)).assert_outcomes(passed=1)


def test_fill_creates_the_tests_own_file(proj, pytester):
    res = proj("import app\n\ndef test_x():\n    app.queues()\n", args=("--mockkit-fill",))
    assert "added 1 stub to mocks/test_orders/test_x.json" in text(res)
    assert (
        json.loads((pytester.path / "mocks/test_orders/test_x.json").read_text())["aws"][0]["operation"] == "ListQueues"
    )


def test_fill_keeps_env_resources_and_expect(proj, pytester):
    doc = {"env": {"A": "1"}, "expect": {"calls": {"sqs.ListQueues": 1}}}
    proj(
        "import app\n\ndef test_x():\n    app.queues()\n",
        {"mocks/test_orders/test_x.json": doc},
        args=("--mockkit-fill",),
    )
    after = json.loads((pytester.path / "mocks/test_orders/test_x.json").read_text())
    assert after["env"] == {"A": "1"} and after["expect"] == doc["expect"] and len(after["aws"]) == 1


# -- env -------------------------------------------------------------------------------------------------
def test_env_from_the_file_and_the_marker_wins(proj):
    test = """
import os, pytest

def test_file():
    assert os.environ["A"] == "file" and os.environ["J"] == '{"a": 1}' and os.environ["B"] == "{other}"

@pytest.mark.mockkit(env={"A": "marker", "Q": "{queue.jobs}"})
def test_marker():
    assert os.environ["A"] == "marker" and os.environ["B"] == "file-b"
    assert os.environ["Q"].endswith("/jobs") and os.environ["Q"] == os.environ["Q2"]
"""
    files = {
        "mocks/test_orders/test_file.json": {"env": {"A": "file", "J": '{"a": 1}', "B": "{other}"}},
        "mocks/test_orders/test_marker.json": {
            "env": {"A": "file", "B": "file-b", "Q2": "{queue.jobs}"},
            "resources": {"queues": ["jobs"]},
        },
    }
    proj(test, files).assert_outcomes(passed=2)


def test_env_is_gone_after_the_test(proj):
    test = "import os\n\ndef test_a():\n    assert os.environ['A'] == '1'\n\n"
    test += "def test_b():\n    assert 'A' not in os.environ\n"
    proj(test, {"mocks/test_orders/test_a.json": {"env": {"A": "1"}}}).assert_outcomes(passed=2)


@pytest.mark.parametrize(
    "doc, needle",
    [
        ({"env": {"Q": "{queue.shpi}"}, "resources": {"queues": ["ship"]}}, "{queue.shpi} names no queue"),
        ({"env": {"Q": 3}}, "env.Q must be text"),
        ({"evn": {"Q": "1"}}, "unknown top-level key(s) ['evn']"),
        ({"resources": {"queue": ["a"]}}, "resources: unknown key(s) ['queue']"),
        ({"expect": {"queue": {"a": []}}}, "expect: unknown key(s) ['queue']"),
        ({"expect": {"queues": {"ship": []}}}, "expect.queues.ship: no such name in resources.queues"),
        ({"expect": {"calls": {"sqs.SendMessage": "1"}}}, "expect.calls.sqs.SendMessage must be a count"),
        ({"resources": {"tables": {"t": {"keys": "pk"}}}}, "resources.tables.t: unknown key(s) ['keys']"),
        ({"resources": {"tables": {"t": [{"id": 1}]}}}, "has no 'pk'"),
        ({"resources": {"buckets": {"b": {"k": 5}}}}, "resources.buckets.b.k must be text"),
        ({"resources": {"queues": ["a", "a"]}}, "queue a is declared twice"),
    ],
)
def test_a_mistake_in_the_file_is_an_error_before_the_test_runs(proj, doc, needle):
    res = proj("def test_x():\n    pass\n", {"mocks/test_orders/test_x.json": doc})
    res.assert_outcomes(errors=1)
    assert needle in text(res)


# -- resources and expect ----------------------------------------------------------------------------------
def variant(**changes):
    doc = json.loads(json.dumps(SHIP))
    for path, value in changes.items():
        part, name = path.split("__")
        doc["expect"][part][name] = value
    return doc


@pytest.mark.parametrize(
    "doc, needle",
    [
        (variant(tables__orders=[{"pk": "o-1", "status": "shipped"}]), "expect.tables.orders: the table holds"),
        (variant(tables__orders=[{"pk": "o-1"}]), "expect.tables.orders"),  # exact: a missing field counts
        (variant(tables__orders=[]), "expect.tables.orders"),
        (variant(queues__ship=[]), "expect.queues.ship: the queue holds"),
        (variant(queues__ship=[{"id": "o-1"}]), "expect.queues.ship"),
        (variant(queues__ship=[{"id": "o-1", "label": "LBL-1"}] * 2), "expect.queues.ship"),
        ({**SHIP, "expect": {"calls": {"sqs.SendMessage": 2}}}, "expect.calls"),
        ({**SHIP, "expect": {"calls": {"s3.GetObject": 0}}}, "expect.calls"),
        ({**SHIP, "expect": {"buckets": {"labels": {}}}}, "expect.buckets.labels: the bucket holds"),
    ],
)
def test_a_wrong_expectation_fails_the_test_itself(proj, doc, needle):
    res = proj(TEST, {"mocks/test_orders/test_ship.json": doc})
    res.assert_outcomes(failed=1)  # a failure of the test, not an error after it
    assert needle in text(res)


@pytest.mark.parametrize(
    "expect",
    [
        {"calls": {"sqs.SendMessage": 1, "s3.GetObject": 1, "s3.DeleteObject": 0}},
        {"buckets": {"labels": {"o-1.txt": "LBL-1"}}},
        {"queues": {"ship": [{"id": {"$regex": "^o-"}, "label": "LBL-1"}]}},
        {"tables": {"orders": [{"pk": "o-1", "status": {"$regex": "ship"}}]}},
    ],
)
def test_expectations_that_hold(proj, expect):
    proj(TEST, {"mocks/test_orders/test_ship.json": {**SHIP, "expect": expect}}).assert_outcomes(passed=1)


def test_expect_is_not_run_when_the_test_body_failed_and_xfail_stays_xfail(proj):
    bad = variant(tables__orders=[])
    test = """
import app, pytest

def test_ship():
    assert app.ship("o-1") == "nope"

@pytest.mark.xfail(strict=True)
def test_known():
    assert app.ship("o-1") == "queued"
"""
    files = {"mocks/test_orders/test_ship.json": bad, "mocks/test_orders/test_known.json": bad}
    res = proj(test, files)
    res.assert_outcomes(failed=1, xfailed=1)
    assert "expect.tables" not in text(res).split("test_known")[0]


def test_nothing_leaks_into_the_next_test(proj):
    test = (
        TEST
        + "\ndef test_after():\n    import os\n    assert 'SHIP_QUEUE' not in os.environ\n"
        + "    assert app.queues() == ['u']\n"
    )
    files = {"mocks/test_orders/test_ship.json": SHIP, "mocks/test_orders/test_after.json": LIST}
    proj(test, files).assert_outcomes(passed=2)


def test_sort_keys_numbers_binary_fifo_and_topics(proj, pytester):
    (pytester.path / "mocks/test_orders").mkdir(parents=True)
    (pytester.path / "mocks/test_orders/logo.bin").write_bytes(b"\x00\x01\xff")
    test = """
import os, boto3
from decimal import Decimal

def test_all():
    t = boto3.resource("dynamodb").Table("prices")
    assert t.get_item(Key={"sku": "a", "day": 2})["Item"]["price"] == Decimal("19.99")
    t.put_item(Item={"sku": "b", "day": 1, "price": Decimal("0.1"), "tags": {"x", "y"}, "big": 10**17 + 1})
    s3 = boto3.client("s3")
    assert s3.get_object(Bucket="files", Key="raw")["Body"].read() == b"\\x00\\x01\\xff"
    assert s3.get_object(Bucket="files", Key="logo")["Body"].read() == b"\\x00\\x01\\xff"
    s3.put_object(Bucket="files", Key="out", Body=b"\\xfe")
    sqs = boto3.client("sqs")
    for n in (1, 2, 3):
        sqs.send_message(QueueUrl=os.environ["Q"], MessageBody=f"m{n}", MessageGroupId="g",
                         MessageDeduplicationId=str(n))
    boto3.client("sns").publish(TopicArn=os.environ["T"], Message="hi")
    assert os.environ["T"].startswith("arn:aws:sns:")
"""
    doc = {
        "env": {"Q": "{queue.jobs.fifo}", "T": "{topic.news}"},
        "resources": {
            "tables": {"prices": {"key": "sku", "sort": "day", "items": [{"sku": "a", "day": 2, "price": 19.99}]}},
            "queues": ["jobs.fifo"],
            "topics": ["news"],
            "buckets": {"files": {"raw": {"$b64": "AAH/"}, "logo": {"file": "logo.bin"}}},
        },
        "expect": {
            "queues": {"jobs.fifo": ["m1", "m2", "m3"]},
            "tables": {
                "prices": [
                    {"sku": "b", "day": 1, "price": 0.1, "tags": ["x", "y"], "big": 100000000000000001},
                    {"sku": "a", "day": 2, "price": 19.99},
                ]
            },
            "buckets": {"files": {"raw": {"$b64": "AAH/"}, "logo": {"file": "logo.bin"}, "out": {"$b64": "/g=="}}},
        },
    }
    proj(test, {"mocks/test_orders/test_all.json": doc}, name="test_orders").assert_outcomes(passed=1)
    doc["expect"]["queues"]["jobs.fifo"] = ["m2", "m1", "m3"]  # a FIFO queue is compared in order
    doc["expect"]["tables"]["prices"][0]["big"] = 100000000000000000  # numbers are compared exactly
    res = proj(test, {"mocks/test_orders/test_all.json": doc})
    res.assert_outcomes(failed=1)
    assert "expect.queues.jobs.fifo" in text(res) and "expect.tables.prices" in text(res)


def test_many_messages_and_a_late_call_from_a_thread(proj):
    test = """
import os, threading, time, boto3

def test_many():
    sqs, url = boto3.client("sqs"), os.environ["Q"]
    def late():
        time.sleep(0.2)
        sqs.send_message(QueueUrl=url, MessageBody="late")
    for n in range(25):
        sqs.send_message(QueueUrl=url, MessageBody=str(n))
    threading.Thread(target=late).start()
"""
    doc = {
        "env": {"Q": "{queue.q}"},
        "resources": {"queues": ["q"]},
        "expect": {"queues": {"q": [*map(str, range(25)), "late"]}, "calls": {"sqs.SendMessage": 26}},
    }
    proj(
        test, {"mocks/test_orders/test_many.json": doc}, ini="mockkit_auto = true\nmockkit_offline = true"
    ).assert_outcomes(passed=1)


def test_resources_cannot_be_recorded_or_loaded_mid_test(proj, tmp_path, monkeypatch):
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"resources": {"queues": ["q"]}}))
    with pytest.raises(MockError, match="cannot be recorded"):
        Kit("a.json", base=tmp_path, record=True).__enter__()
    with Kit(base=tmp_path) as kit, pytest.raises(MockError, match="before it starts"):
        kit.load("a.json")


def test_kit_without_pytest_sets_env_runs_expect_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("KEEP", "old")
    doc = {
        "env": {"Q": "{queue.q}", "KEEP": "new"},
        "resources": {"queues": ["q"]},
        "expect": {"queues": {"q": ["hi"]}},
    }
    (tmp_path / "a.json").write_text(json.dumps(doc))
    with Kit("a.json", base=tmp_path, env={"EXTRA": "1"}):
        assert os.environ["KEEP"] == "new" and os.environ["EXTRA"] == "1"
        boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody="hi")
    assert os.environ["KEEP"] == "old" and "Q" not in os.environ and "EXTRA" not in os.environ
    with pytest.raises(MockError, match="expect.queues.q: the queue holds"), Kit("a.json", base=tmp_path):
        pass
    assert os.environ["KEEP"] == "old" and "Q" not in os.environ
