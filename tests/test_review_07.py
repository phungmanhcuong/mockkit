"""0.7 review rounds: one test per accepted finding."""

import json
import os
import threading
import time

import boto3
import pytest

from mockkit import Kit, MockError
from mockkit.aws import AwsMock, answer_problems, service_model, write_recording

LIST = {"aws": [{"service": "sqs", "operation": "ListQueues", "response": {"QueueUrls": ["u"]}}]}


@pytest.fixture
def proj(pytester, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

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


def kit_for(tmp_path, doc, **kw):
    (tmp_path / "a.json").write_text(json.dumps(doc))
    return Kit("a.json", base=tmp_path, **kw)


@pytest.fixture
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


# -- R3: answers and waiters ---------------------------------------------------------------------------------
def test_r3_a_waiter_config_that_is_not_an_object_fails_as_without_mockkit():
    stub = {"service": "dynamodb", "operation": "DescribeTable", "response": {"Table": {"TableStatus": "ACTIVE"}}}
    with AwsMock([stub]):
        waiter = boto3.client("dynamodb", region_name="us-east-1").get_waiter("table_exists")
        for bad in (None, [("Delay", 5)], "x"):
            with pytest.raises((AttributeError, TypeError)):
                waiter.wait(TableName="t", WaiterConfig=bad)
        with pytest.raises(ValueError):
            waiter.wait(TableName="t", WaiterConfig={"Delay": float("nan")})


def test_r3_a_document_answer_must_be_real_json():
    shape = service_model("bedrock-runtime").operation_model("Converse").output_shape
    block = {"output": {"message": {"role": "assistant", "content": [{"toolUse": {"input": {"x": float("nan")}}}]}}}
    assert "toolUse.input" in "\n".join(answer_problems(block, shape))


def test_r3_a_blob_that_is_not_base64_is_a_clear_error():
    with pytest.raises(MockError, match="CiphertextBlob"):
        AwsMock([{"service": "kms", "operation": "Encrypt", "response": {"CiphertextBlob": "not base64!"}}])


# -- R3: the file found by name ----------------------------------------------------------------------------------
def test_r3_a_parameter_id_with_colons_does_not_change_the_file_name(proj):
    test = """
import app_none, pytest
import boto3

@pytest.mark.parametrize("arn", ["arn:aws:iam::123456789012:role/r", "a::b"])
def test_role(arn):
    assert boto3.client("sqs").list_queues()["QueueUrls"] == ["u"]
"""
    res = proj(test.replace("import app_none, pytest", "import pytest"), {"mocks/test_orders/test_role.json": LIST})
    res.assert_outcomes(passed=2)


def test_r3_an_unused_file_is_reported_for_every_test_so_xfail_cannot_hide_it(proj):
    test = """
import pytest

@pytest.mark.xfail
def test_a():
    pass

def test_b():
    pass
"""
    res = proj(test, {"mocks/test_orders/typo.json": LIST})
    assert "no test in test_orders.py uses ['typo.json']" in text(res)
    assert res.ret != 0 and res.parseoutcomes().get("errors", 0) >= 1


def test_r3_a_tests_own_file_counts_only_when_that_test_uses_it(proj):
    """Without mockkit_auto an unmarked test never loads its file; with a file in the marker the own file is not
    loaded either. Both would be silently unused."""
    test = """
import pytest

@pytest.mark.mockkit
def test_marked():
    pass

def test_unmarked():
    pass
"""
    files = {"mocks/test_orders/test_unmarked.json": LIST}
    res = proj(test, files, ini="mockkit_offline = true")
    assert "uses ['test_unmarked.json']" in text(res)
    test = """
import boto3, pytest

@pytest.mark.mockkit("mocks/shared.json")
def test_named():
    assert boto3.client("sqs").list_queues()["QueueUrls"] == ["u"]
"""
    res = proj(test, {"mocks/shared.json": LIST, "mocks/test_other/test_named.json": LIST}, name="test_other")
    assert "no test in test_other.py uses ['test_named.json']" in text(res)


def test_r3_a_doctest_in_the_file_does_not_break_the_message(proj):
    test = '''
def add(a, b):
    """
    >>> add(1, 2)
    3
    """
    return a + b

def test_a():
    pass
'''
    res = proj(test, {"mocks/test_orders/old.json": LIST}, args=("--doctest-modules",))
    assert "no test in test_orders.py uses ['old.json']" in text(res) and "object has no attribute" not in text(res)


def test_r3_deselecting_in_one_file_keeps_the_check_in_the_others(proj, pytester):
    pytester.makepyfile(
        test_slow="import pytest\n\n@pytest.mark.slow\ndef test_s():\n    pass\n\ndef test_t():\n    pass\n"
    )
    ini = "mockkit_offline = true\nmockkit_auto = true\nmarkers = slow\naddopts = -m 'not slow'"
    res = proj("def test_a():\n    pass\n", {"mocks/test_orders/typo.json": LIST}, ini=ini)
    assert "uses ['typo.json']" in text(res)
    res = proj(
        "def test_a():\n    pass\n", {"mocks/test_orders/typo.json": LIST}, ini=ini, args=("test_slow.py::test_t",)
    )
    res.assert_outcomes(passed=1)


def test_r3_a_json_file_used_as_bucket_content_is_not_an_unused_mock_file(proj):
    doc = {
        "resources": {"buckets": {"data-bkt": {"data.json": {"file": "payload.json"}}}},
        "expect": {"buckets": {"data-bkt": {"data.json": {"file": "payload.json"}}}},
    }
    files = {"mocks/test_orders/test_a.json": doc, "mocks/test_orders/payload.json": '{"any": "thing", "evn": 1}'}
    proj("def test_a():\n    pass\n", files).assert_outcomes(passed=1)


# -- R3: env, resources, expect ----------------------------------------------------------------------------------
def test_r3_a_region_in_env_is_set_before_the_resources_are_made(proj):
    test = """
import os, boto3

def test_region():
    assert os.environ["AWS_DEFAULT_REGION"] == "eu-west-1"
    assert boto3.resource("dynamodb").Table("orders").get_item(Key={"pk": "1"})["Item"] == {"pk": "1"}
    assert "eu-west-1" in os.environ["Q"]
"""
    doc = {
        "env": {"AWS_DEFAULT_REGION": "eu-west-1", "Q": "{queue.q}"},
        "resources": {"tables": {"orders": [{"pk": "1"}]}, "queues": ["q"]},
        "expect": {"tables": {"orders": [{"pk": "1"}]}, "queues": {"q": []}},
    }
    proj(test, {"mocks/test_orders/test_region.json": doc}).assert_outcomes(passed=1)


def test_r3_kit_alone_sets_the_region_before_the_resources_too(tmp_path, region):
    doc = {"env": {"AWS_DEFAULT_REGION": "eu-west-1", "Q": "{queue.q}"}, "resources": {"queues": ["q"]}}
    with kit_for(tmp_path, doc):
        assert "eu-west-1" in os.environ["Q"]
    assert os.environ["AWS_DEFAULT_REGION"] == "us-east-1"


def test_r3_looking_at_a_queue_does_not_take_messages_from_a_worker_thread(tmp_path, region):
    """The first look happens when the test body ends; a worker thread may still be reading the queue."""
    doc = {
        "env": {"Q": "{queue.jobs}"},
        "resources": {"queues": ["jobs"], "tables": {"done": []}},
        "expect": {"queues": {"jobs": []}, "tables": {"done": [{"pk": "1"}]}},
    }
    with kit_for(tmp_path, doc):
        sqs, url = boto3.client("sqs"), os.environ["Q"]
        table = boto3.resource("dynamodb").Table("done")

        def worker():
            time.sleep(0.2)
            for m in sqs.receive_message(QueueUrl=url).get("Messages", []):
                table.put_item(Item=json.loads(m["Body"]))
                sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])

        sqs.send_message(QueueUrl=url, MessageBody='{"pk": "1"}')
        threading.Thread(target=worker).start()


def test_r3_a_message_received_but_not_deleted_or_delayed_is_still_in_the_queue(tmp_path, region):
    doc = {"env": {"Q": "{queue.q}"}, "resources": {"queues": ["q"]}, "expect": {"queues": {"q": []}}}
    with pytest.raises(MockError, match="expect.queues.q: the queue holds"), kit_for(tmp_path, doc, settle=0):
        sqs, url = boto3.client("sqs"), os.environ["Q"]
        sqs.send_message(QueueUrl=url, MessageBody="a")
        assert sqs.receive_message(QueueUrl=url)["Messages"]  # and no delete: the message comes back later
    with pytest.raises(MockError, match="expect.queues.q: the queue holds"), kit_for(tmp_path, doc, settle=0):
        boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody="later", DelaySeconds=30)


def test_r3_a_text_body_is_compared_as_text_and_an_object_as_json(tmp_path, region):
    doc = {
        "env": {"Q": "{queue.q}"},
        "resources": {"queues": ["q"]},
        "expect": {"queues": {"q": ["42", "Infinity", "true", {"a": 1.0}, [1, 2]]}},
    }
    with kit_for(tmp_path, doc):
        for body in ("42", "Infinity", "true", '{"a": 1}', "[1, 2]"):
            boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody=body)


def test_r3_a_dynamodb_set_is_compared_in_any_order(tmp_path, region):
    from decimal import Decimal

    want = [{"pk": "1", "nums": [1.5, 2, 10], "tags": ["b", "a"]}]
    doc = {"resources": {"tables": {"t": []}}, "expect": {"tables": {"t": want}}}
    with kit_for(tmp_path, doc):
        item = {"pk": "1", "nums": {Decimal("10"), Decimal("2"), Decimal("1.5")}, "tags": {"a", "b"}}
        boto3.resource("dynamodb").Table("t").put_item(Item=item)
    doc["expect"]["tables"]["t"][0]["nums"] = [1.5, 2]
    with pytest.raises(MockError, match="expect.tables.t"), kit_for(tmp_path, doc, settle=0):
        boto3.resource("dynamodb").Table("t").put_item(Item=item)


def test_r3_a_failed_start_leaves_no_moto_and_no_env_behind(tmp_path, region, monkeypatch):
    monkeypatch.setenv("KEEP", "old")
    doc = {"env": {"KEEP": "new", "Q": "{queue.q}"}, "resources": {"queues": ["q"], "tables": {"t": [{"pk": []}]}}}
    with pytest.raises(Exception):  # noqa: B017 - moto refuses a list as a key; any error must clean up
        kit_for(tmp_path, doc).__enter__()
    assert os.environ["KEEP"] == "old" and "Q" not in os.environ
    from moto.core.models import botocore_stubber

    assert not botocore_stubber.enabled


def test_r3_a_recording_keeps_env_and_expect(tmp_path):
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"env": {"A": "1"}, "expect": {"calls": {"sts.GetCallerIdentity": 1}}, "aws": []}))
    write_recording(f, [{"service": "sts", "operation": "GetCallerIdentity", "response": {"Account": "1"}}])
    after = json.loads(f.read_text())
    assert after["env"] == {"A": "1"} and after["expect"] and len(after["aws"]) == 1


def test_r3_recording_a_new_test_writes_its_own_file_but_not_an_empty_one(tmp_path):
    with Kit("mocks/t/test_new.json", base=tmp_path, record=True, fill=False):
        pass
    assert not (tmp_path / "mocks/t/test_new.json").exists(), "nothing was recorded: no empty file"


# -- R4 ----------------------------------------------------------------------------------------------------------
def test_r4_an_answer_for_an_operation_without_one_must_be_left_out():
    for bad in ([], "", 0, False, {"a": 1}):
        with pytest.raises(MockError, match="returns no body"):
            AwsMock([{"service": "sqs", "operation": "DeleteMessage", "response": bad}])
    AwsMock([{"service": "sqs", "operation": "DeleteMessage", "response": {}}])


def test_r4_a_fixture_named_before_mockkit_is_mocked_without_a_marker_too(proj):
    test = """
import boto3, pytest

@pytest.fixture
def app(mockkit):
    try:
        with mockkit.expect_no_stub():
            return boto3.client("sqs").list_queues()
    except Exception as e:
        return type(e).__name__

def test_x(app, mockkit):
    assert app == "MockError"  # no stub: mockkit took the call. In 0.6 it went out (the offline guard refused it)
"""
    proj(test, ini="mockkit_offline = true").assert_outcomes(passed=1)


def test_r4_a_failed_start_does_not_undo_what_another_fixture_patched(proj):
    test = """
import os, pytest

@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("DB_URL", "memory")
    yield
    assert os.environ.get("DB_URL") == "memory", "undone before this fixture ended"

def test_x(db, mockkit):
    pass
"""
    res = proj(test, {"mocks/test_orders/test_x.json": "{not json"}, ini="mockkit_offline = true")
    assert "undone before this fixture ended" not in text(res)
    res.assert_outcomes(errors=1)


def test_r4_the_unused_file_message_names_only_files_that_would_be_used(proj):
    test = """
import pytest

@pytest.mark.mockkit
def test_a():
    pass

@pytest.mark.mockkit("mocks/shared.json")
def test_b():
    pass
"""
    res = proj(test, {"mocks/shared.json": LIST, "mocks/test_orders/typo.json": LIST}, ini="mockkit_offline = true")
    line = next(x for x in text(res).splitlines() if "no test in test_orders.py uses" in x)
    assert "test_a.json" in line and "test_b.json" not in line


def test_r4_comparing_many_equal_messages_is_fast():
    from mockkit.scene import same_items

    want = [{"type": "ping"}] * 40 + [{"type": "stop"}]
    start = time.monotonic()
    assert not same_items(want, [{"type": "ping"}] * 40 + [{"type": "other"}])
    assert same_items(want, [{"type": "stop"}] + [{"type": "ping"}] * 40)
    assert same_items([{"a": {"$regex": "."}}, {"a": "x"}], [{"a": "x"}, {"a": "y"}])  # needs the right pairing
    assert time.monotonic() - start < 2


def test_r4_match_operators_inside_expect_know_sets_and_exact_numbers(tmp_path, region):
    from decimal import Decimal

    rows = {"$unordered": [{"tags": ["b", "a"], "price": 19.99}, {"tags": ["c"], "price": 1}]}
    doc = {"resources": {"tables": {"t": []}}, "expect": {"tables": {"t": [{"pk": "1", "rows": rows}]}}}
    item = {"pk": "1", "rows": [{"tags": {"c"}, "price": 1}, {"tags": {"a", "b"}, "price": Decimal("19.99")}]}
    with kit_for(tmp_path, doc):
        boto3.resource("dynamodb").Table("t").put_item(Item=item)
    rows["$unordered"][0]["price"] = 19.98
    with pytest.raises(MockError, match="expect.tables.t"), kit_for(tmp_path, doc, settle=0):
        boto3.resource("dynamodb").Table("t").put_item(Item=item)


def test_r4_two_binary_objects_of_the_same_length_look_different_in_the_message(tmp_path, region):
    doc = {
        "resources": {"buckets": {"bin-bkt": {"a.bin": {"$b64": "gAE="}}}},
        "expect": {"buckets": {"bin-bkt": {"a.bin": {"$b64": "gAI="}}}},
    }
    with pytest.raises(MockError) as e, kit_for(tmp_path, doc, settle=0):
        pass
    assert "gAE=" in str(e.value) and "gAI=" in str(e.value)


def test_r4_a_misspelled_call_in_expect_is_an_error_when_the_file_is_loaded(tmp_path):
    for bad, needle in (("sqs.send_message", "service.Operation"), ("sqs.SendMesage", "did you mean")):
        with pytest.raises(MockError, match=needle):
            kit_for(tmp_path, {"expect": {"calls": {bad: 0}}})


def test_r4_one_test_can_opt_out_of_mockkit_auto(proj):
    test = """
import os, pytest
from botocore.model import ServiceModel

@pytest.mark.no_mockkit
def test_real_thing(request):
    assert "mockkit" not in request.fixturenames and "A" not in os.environ

def test_mocked():
    assert os.environ["A"] == "1"
"""
    files = {"mocks/test_orders/test_mocked.json": {"env": {"A": "1"}}}
    proj(test, files, args=("--strict-markers",)).assert_outcomes(passed=2)
    files["mocks/test_orders/test_real_thing.json"] = {"env": {"A": "1"}}
    assert "uses ['test_real_thing.json']" in text(proj(test, files))


def test_r4_an_empty_bucket_can_be_declared_and_checked(tmp_path, region):
    doc = {
        "resources": {"buckets": {"out-bkt": {}}},
        "expect": {"buckets": {"out-bkt": {"a.txt": "done"}}},
    }
    with kit_for(tmp_path, doc):
        boto3.client("s3").put_object(Bucket="out-bkt", Key="a.txt", Body=b"done")


# -- R5 ----------------------------------------------------------------------------------------------------------
def test_r5_a_failed_expectation_is_seen_by_other_plugins_call_hooks(proj, pytester):
    pytester.makeconftest(
        """
import pytest

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    outcome = yield
    print("SEEN", "failed" if outcome.excinfo else "passed")
"""
    )
    doc = {"expect": {"calls": {"sqs.ListQueues": 1}}}
    res = proj("def test_x():\n    pass\n", {"mocks/test_orders/test_x.json": doc}, args=("-s",))
    res.assert_outcomes(failed=1)
    assert "SEEN failed" in text(res)


def test_r5_a_mock_file_with_a_json_mistake_is_reported_as_that(proj):
    files = {
        "mocks/test_orders/test_x.json": '{"resources": {"buckets": {"bkt-one": {"a": {"file": "payload.json"}}}},}',
        "mocks/test_orders/payload.json": "{}",
    }
    res = proj("def test_x():\n    pass\n", files)
    res.assert_outcomes(errors=1)
    assert "test_x.json" in text(res) and "no test in test_orders.py uses" not in text(res)


def test_r5_a_failed_expectation_shows_the_error_a_thread_hid(tmp_path, region):
    doc = {
        "env": {"Q": "{queue.q}"},
        "resources": {"queues": ["q"]},
        "expect": {"queues": {"q": ["done"]}},
    }
    with pytest.raises(MockError) as e, kit_for(tmp_path, doc, settle=0):

        def worker():
            try:
                boto3.client("dynamodb").get_item(TableName="t", Key={"pk": {"S": "1"}})  # no stub: the cause
                boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody="done")
            except Exception:
                pass  # code that catches everything hides it

        t = threading.Thread(target=worker)
        t.start()
        t.join()
    assert "expect.queues.q" in str(e.value) and "no stub for dynamodb.GetItem" in str(e.value)


def test_r5_the_end_checks_look_where_the_resources_were_made(tmp_path, region, monkeypatch):
    doc = {"resources": {"tables": {"t": [{"pk": "1"}]}}, "expect": {"tables": {"t": [{"pk": "1"}]}}}
    with kit_for(tmp_path, doc):
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")  # the code under test switched region


def test_r5_a_kit_used_twice_checks_twice(tmp_path, region):
    doc = {"env": {"Q": "{queue.q}"}, "resources": {"queues": ["q"]}, "expect": {"queues": {"q": ["hi"]}}}
    kit = kit_for(tmp_path, doc)
    with kit:
        boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody="hi")
    kit.settle = 0
    with pytest.raises(MockError, match="expect.queues.q"), kit:
        pass


def test_r5_json_text_with_infinity_is_a_mismatch_not_a_crash(tmp_path, region):
    want = [{"pk": "1", "raw": {"$json": {"x": 1}}}]
    doc = {"resources": {"tables": {"t": [{"pk": "1", "raw": '{"x": Infinity}'}]}}, "expect": {"tables": {"t": want}}}
    with pytest.raises(MockError, match="expect.tables.t"), kit_for(tmp_path, doc, settle=0):
        pass


# -- R6 ----------------------------------------------------------------------------------------------------------
def test_r6_no_mockkit_on_a_test_wins_over_a_mockkit_marker_on_its_module(proj):
    test = """
import os, pytest

pytestmark = pytest.mark.mockkit(env={"A": "1"})

@pytest.mark.no_mockkit
def test_live():
    assert "A" not in os.environ

def test_mocked():
    assert os.environ["A"] == "1"

@pytest.mark.no_mockkit
class TestLive:
    @pytest.mark.mockkit(env={"A": "2"})
    def test_back_on(self):
        assert os.environ["A"] == "2"
"""
    proj(test, ini="mockkit_offline = true").assert_outcomes(passed=3)


def test_r6_the_unused_file_message_says_when_its_test_has_the_mocks_off(proj):
    test = """
import pytest

@pytest.mark.mockkit
def test_a():
    pass

def test_b():
    pass
"""
    res = proj(test, {"mocks/test_orders/test_b.json": LIST}, ini="mockkit_offline = true")
    assert "test_b.json belongs to a test that runs without the mocks" in text(res)


# -- R7 ----------------------------------------------------------------------------------------------------------
def test_r7_batch_get_item_always_has_responses():
    with AwsMock([{"service": "dynamodb", "operation": "BatchGetItem", "response": {}}]):
        r = boto3.client("dynamodb", region_name="us-east-1").batch_get_item(
            RequestItems={"t": {"Keys": [{"pk": {"S": "a"}}]}}
        )
    assert r["Responses"] == {} and r["UnprocessedKeys"] == {}


def test_r7_a_test_that_takes_the_fixture_has_the_mocks_on_whatever_no_mockkit_says(proj):
    test = """
import boto3, pytest

pytestmark = pytest.mark.no_mockkit

def test_u(mockkit):
    assert boto3.client("sqs").list_queues()["QueueUrls"] == ["u"]
"""
    proj(test, {"mocks/test_orders/test_u.json": LIST}).assert_outcomes(passed=1)


def test_r7_a_mockkit_marker_beyond_a_no_mockkit_marker_does_not_reach_the_test(proj):
    test = """
import os, pytest

pytestmark = pytest.mark.mockkit("mocks/shared.json", env={"OUTER": "1"})

@pytest.mark.no_mockkit
class TestX:
    @pytest.mark.mockkit(env={"INNER": "1"})
    def test_a(self):
        assert os.environ["INNER"] == "1" and "OUTER" not in os.environ
"""
    proj(test, {"mocks/shared.json": {"env": {"S": "1"}}}, ini="mockkit_offline = true").assert_outcomes(passed=1)


def test_r7_a_json_mistake_in_a_skipped_tests_file_is_still_an_error(proj):
    test = """
import pytest

@pytest.mark.skip
def test_old():
    pass

def test_ok():
    pass
"""
    res = proj(test, {"mocks/test_orders/test_old.json": "{not json", "mocks/test_orders/typo.json": LIST})
    assert res.ret != 0 and "test_old.json" in text(res)


def test_r7_the_hint_for_a_no_mockkit_test_does_not_suggest_the_switch_that_is_on(proj):
    test = """
import pytest

@pytest.mark.no_mockkit
def test_live():
    pass

def test_ok():
    pass
"""
    res = proj(test, {"mocks/test_orders/test_live.json": LIST})
    assert "test_live.json belongs to a test marked no_mockkit" in text(res)
    assert "set mockkit_auto = true" not in text(res)


# -- R8 ----------------------------------------------------------------------------------------------------------
def test_r8_no_mockkit_on_one_parameter_set_turns_the_mocks_off_for_it(proj):
    test = """
import os, pytest

@pytest.mark.mockkit(env={"A": "1"})
@pytest.mark.parametrize("x", [pytest.param(1, marks=pytest.mark.no_mockkit), 2])
def test_p(x):
    assert ("A" in os.environ) == (x == 2)
"""
    proj(test, ini="mockkit_offline = true").assert_outcomes(passed=2)


def test_r8_a_json_body_with_leading_space_is_compared_as_json(tmp_path, region):
    doc = {"env": {"Q": "{queue.q}"}, "resources": {"queues": ["q"]}, "expect": {"queues": {"q": [{"id": 1}]}}}
    with kit_for(tmp_path, doc):
        boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody=' \n{"id": 1}')


def test_r8_a_section_of_the_wrong_kind_is_a_mock_error(tmp_path):
    for doc in ({"aws": None}, {"aws": {"service": "s3"}}, {"http": "x"}):
        with pytest.raises(MockError):
            kit_for(tmp_path, doc)


def test_r8_offline_can_be_switched_off_for_one_run(proj, monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "sandbox")  # offline would take it away
    test = "import os\n\ndef test_x():\n    assert os.environ.get('AWS_PROFILE') == 'sandbox'\n"
    res = proj(test, ini="mockkit_offline = true", args=("-o", "mockkit_offline=false"))
    res.assert_outcomes(passed=1)


# -- R9 ----------------------------------------------------------------------------------------------------------
def test_r9_a_mock_file_is_checked_even_when_no_test_of_the_file_turns_the_mocks_on(proj):
    """The only test lacks the marker: its file would never be loaded, and nothing would say so."""
    res = proj("def test_charge():\n    pass\n", {"mocks/test_orders/test_charge.json": LIST}, ini="")
    assert res.ret != 0
    assert "test_charge.json belongs to a test that runs without the mocks" in text(res)


def test_r9_a_number_in_the_failure_message_looks_like_a_number(tmp_path, region):
    from decimal import Decimal

    doc = {"resources": {"tables": {"t": []}}, "expect": {"tables": {"t": [{"pk": "1", "price": 20.5}]}}}
    with pytest.raises(MockError) as e, kit_for(tmp_path, doc, settle=0):
        boto3.resource("dynamodb").Table("t").put_item(Item={"pk": "1", "price": Decimal("19.99")})
    assert '"price": 19.99' in str(e.value)


# -- R10 ---------------------------------------------------------------------------------------------------------
def test_r10_json_written_with_the_json_operator_matches_a_json_message(tmp_path, region):
    """A queue message that holds JSON is already read as JSON; `$json`, a habit from stubs, must not fail on it."""
    want = [{"$json": {"id": "o-1", "at": {"$regex": "^2026"}}}]
    doc = {"env": {"Q": "{queue.q}"}, "resources": {"queues": ["q"]}, "expect": {"queues": {"q": want}}}
    with kit_for(tmp_path, doc):
        boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody='{"id": "o-1", "at": "2026-12-05"}')
    with pytest.raises(MockError, match="expect.queues.q"), kit_for(tmp_path, doc, settle=0):
        boto3.client("sqs").send_message(QueueUrl=os.environ["Q"], MessageBody='{"id": "o-2", "at": "2026-12-05"}')
