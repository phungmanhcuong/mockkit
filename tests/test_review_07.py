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
    assert "no test in test_orders.py uses ['old.json']" in text(res) and "AttributeError" not in text(res)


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
