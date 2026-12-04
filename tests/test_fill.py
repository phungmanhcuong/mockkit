"""0.6: easier test setup. Stub suggestions, --mockkit-fill, mockkit_offline, env= on the marker, server URL hint."""

import json
import re

import boto3
import pytest

from mockkit import Kit, MockError
from mockkit.aws import AwsMock

R = "ap-southeast-1"
Q = f"https://sqs.{R}.amazonaws.com/123456789012/audit"


def pasted(err):
    return json.loads(str(err.value).split("fill in the answer):\n", 1)[1])


def sqs():
    return boto3.client("sqs", region_name=R)


# -- better suggestions ----------------------------------------------------------------------------------------------
def test_a_timestamp_becomes_a_pattern_so_the_next_run_still_matches():
    sent = "2026-12-04T10:55:29Z"
    with AwsMock([]), pytest.raises(MockError) as e:
        sqs().send_message(QueueUrl=Q, MessageBody=sent)
    rule = pasted(e)["aws"][0]["match"]["MessageBody"]
    assert set(rule) == {"$regex"}
    for later in ("2026-12-04T10:55:38Z", "2026-12-04T10:55:38.123+08:00", "2026-12-04 10:55"):
        assert re.search(rule["$regex"], later), later
    assert not re.search(rule["$regex"], "2026-12-04"), "a plain date may be a business date: keep it exact"


def test_a_plain_date_stays_exact():
    with AwsMock([]), pytest.raises(MockError) as e:
        sqs().send_message(QueueUrl=Q, MessageBody="2026-12-04")
    assert pasted(e)["aws"][0]["match"]["MessageBody"] == "2026-12-04"


def test_json_text_becomes_json_and_the_filled_stub_matches():
    body = json.dumps({"refund_id": "r-3f2a9c1b0d4e", "order_id": "o-1", "amount_cents": 500})
    with AwsMock([]), pytest.raises(MockError) as e:
        sqs().send_message(QueueUrl=Q, MessageBody=body)
    doc = pasted(e)
    assert doc["aws"][0]["match"]["MessageBody"] == {
        "$json": {"refund_id": {"$regex": "^r\\-[0-9a-f]{12}$"}, "order_id": "o-1", "amount_cents": 500}
    }
    doc["aws"][0]["response"] = {"MessageId": "m-1"}
    with Kit() as kit:
        kit.load_doc(doc)
        other = json.dumps({"refund_id": "r-000000000000", "order_id": "o-1", "amount_cents": 500})
        assert sqs().send_message(QueueUrl=Q, MessageBody=other)["MessageId"] == "m-1"


def test_long_json_text_is_not_copied():
    body = json.dumps([{"i": i} for i in range(500)])
    with AwsMock([]), pytest.raises(MockError) as e:
        sqs().send_message(QueueUrl=Q, MessageBody=body)
    assert pasted(e)["aws"][0]["match"]["MessageBody"] == {"$exists": True}


def test_json_text_with_dollar_keys_is_not_turned_into_operators():
    body = json.dumps({"$todo": "buy milk"})
    with AwsMock([]), pytest.raises(MockError) as e:
        sqs().send_message(QueueUrl=Q, MessageBody=body)
    rule = pasted(e)["aws"][0]["match"]["MessageBody"]
    assert not (isinstance(rule, dict) and "$json" in rule)


def test_todo_lists_the_field_names_of_the_answer():
    with AwsMock([]), pytest.raises(MockError) as e:
        sqs().receive_message(QueueUrl=Q)
    todo = pasted(e)["aws"][0]["response"]["$todo"]
    assert "Messages[{MessageId, ReceiptHandle" in todo and "Body" in todo


def test_a_long_answer_lists_8_field_names_and_a_count():
    with AwsMock([]), pytest.raises(MockError) as e:
        boto3.client("s3", region_name=R).get_object(Bucket="b", Key="k")
    todo = pasted(e)["aws"][0]["response"]["$todo"]
    assert todo.count(",") == 8 and re.search(r"\+\d+ more$", todo)


# -- the HTTP suggestion under a failed test -------------------------------------------------------------------------
HTTP_TEST = """
import pytest, requests

@pytest.mark.mockkit("mocks/x.json")
def test_it(mockkit):
    r = requests.post(mockkit.url + "/v1/labels", json={"order": "o-1"}, timeout=5)
    r.raise_for_status()
"""


def test_a_failed_http_test_shows_the_stub_to_paste(pytester):
    pytester.makefile(".json", **{"mocks/x": "{}"})
    pytester.makepyfile(test_it=HTTP_TEST)
    out = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider").stdout.str()
    section = out.split("- mockkit -", 1)[1]
    assert "POST /v1/labels (#1): no stub answered" in section
    assert "a stub to start from" in section and '"path": "/v1/labels"' in section and '"order": "o-1"' in section


# -- --mockkit-fill --------------------------------------------------------------------------------------------------
APP = """
import json, os, threading, time
import boto3, requests

R = "ap-southeast-1"
Q = "https://sqs.ap-southeast-1.amazonaws.com/123456789012/jobs"

def ddb():
    return boto3.client("dynamodb", region_name=R)

def get(key):
    return ddb().get_item(TableName="t", Key={"pk": {"S": key}}).get("Item")

def drop(handle):
    boto3.client("sqs", region_name=R).delete_message(QueueUrl=Q, ReceiptHandle=handle)

def label(url):
    r = requests.post(url + "/v1/labels", json={"order": "o-1"}, timeout=5)
    r.raise_for_status()
    return r.json()

def late(seconds):
    def send():
        time.sleep(seconds)
        boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="done")
    threading.Thread(target=send).start()
"""


@pytest.fixture
def fill_project(pytester, monkeypatch):
    pytester.makepyfile(fill_app=APP)
    pytester.makeini("[pytest]\nmockkit_settle = 0.5")  # fill mode waits this long at the end of every test
    monkeypatch.syspath_prepend(pytester.path)
    for k, v in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": R}.items():
        monkeypatch.setenv(k, v)

    def run(body, *args, files=None):
        for name, doc in (files or {}).items():
            p = pytester.path / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(doc))
        pytester.makepyfile(test_it="import pytest, fill_app\n" + body)
        return pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider", *args)

    def doc(name="mocks/x.json"):
        p = pytester.path / name
        return json.loads(p.read_text()) if p.exists() else None

    return run, doc


def test_fill_writes_the_missing_stub_and_the_next_run_refuses_it_unfinished(fill_project):
    run, doc = fill_project
    body = '@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    assert fill_app.get("a")["n"]["N"] == "1"\n'
    out = run(body, "--mockkit-fill")
    out.assert_outcomes(failed=1)
    (stub,) = doc()["aws"]
    assert stub["operation"] == "GetItem" and stub["match"]["Key"] == {"pk": "a"} and "$todo" in stub["response"]
    assert "added 1 stub to mocks/x.json" in out.stdout.str() and "1 $todo left" in out.stdout.str()
    again = run(body)
    again.assert_outcomes(errors=1)
    assert "a `$todo` is left" in again.stdout.str()


def test_fill_never_changes_a_stub_the_user_wrote(fill_project):
    run, doc = fill_project
    mine = {
        "service": "dynamodb",
        "operation": "GetItem",
        "plain": True,
        "match": {"Key": {"pk": "a"}},
        "response": {"Item": {"pk": "a"}},
    }
    body = '@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    fill_app.get("a")\n    fill_app.get("b")\n'
    run(body, "--mockkit-fill", files={"mocks/x.json": {"description": "keep me", "aws": [mine]}})
    d = doc()
    assert d["description"] == "keep me" and d["aws"][0] == mine
    assert len(d["aws"]) == 2 and d["aws"][1]["match"]["Key"] == {"pk": "b"}, "suggested although a GetItem stub exists"


def test_fill_writes_http_stubs(fill_project):
    run, doc = fill_project
    body = '@pytest.mark.mockkit("mocks/x.json")\ndef test_it(mockkit):\n    fill_app.label(mockkit.url)\n'
    run(body, "--mockkit-fill")
    (stub,) = doc()["http"]
    assert stub["method"] == "POST" and stub["path"] == "/v1/labels" and "$todo" in stub["json"]


def test_a_call_with_no_answer_still_has_to_be_checked(fill_project):
    run, doc = fill_project
    body = '@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    fill_app.drop("rh-1")\n'
    run(body, "--mockkit-fill")
    (stub,) = doc()["aws"]
    assert "$todo" in stub and "response" not in stub
    out = run(body)
    out.assert_outcomes(errors=1)
    assert "a `$todo` is left" in out.stdout.str()


def test_fill_includes_a_late_call_from_another_thread(fill_project):
    run, doc = fill_project
    mine = {
        "service": "dynamodb",
        "operation": "GetItem",
        "plain": True,
        "match": {"Key": {"pk": "a"}},
        "response": {"Item": {"pk": "a"}},
    }
    body = '@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    fill_app.get("a")\n    fill_app.late(0.2)\n'
    run(body, "--mockkit-fill", files={"mocks/x.json": {"aws": [mine]}})
    assert [s["operation"] for s in doc()["aws"]] == ["GetItem", "SendMessage"]


def test_a_second_fill_run_adds_no_copy(fill_project):
    run, doc = fill_project
    body = (
        '@pytest.mark.mockkit("mocks/x.json", strict=False)\ndef test_it():\n'
        '    try:\n        fill_app.get("a")\n    except Exception:\n        pass\n'
    )
    run(body, "--mockkit-fill")
    first = doc()
    first["aws"][0]["response"] = {}  # the user answers: no item
    p = json.dumps(first)
    run(body, "--mockkit-fill", files={"mocks/x.json": json.loads(p)})
    assert doc() == json.loads(p)


def test_nothing_missing_writes_nothing(fill_project):
    run, doc = fill_project
    run('@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    pass\n', "--mockkit-fill")
    assert doc() is None


def test_two_xdist_workers_filling_one_file_lose_nothing(fill_project):
    run, doc = fill_project
    body = "".join(
        f'@pytest.mark.mockkit("mocks/x.json")\ndef test_{k}():\n    fill_app.get("{k}")\n' for k in "abcdefgh"
    )
    run(body, "--mockkit-fill", "-n", "4")
    assert sorted(s["match"]["Key"]["pk"] for s in doc()["aws"]) == list("abcdefgh")


def test_fill_and_record_together_are_refused(fill_project):
    run, _ = fill_project
    out = run('@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    pass\n', "--mockkit-fill", "--mockkit-record")
    assert "--mockkit-fill and --mockkit-record" in out.stdout.str() + out.stderr.str()


def test_fill_without_a_mock_file_says_so(fill_project):
    run, _ = fill_project
    out = run("@pytest.mark.mockkit\ndef test_it():\n    fill_app.get('a')\n", "--mockkit-fill")
    assert "--mockkit-fill needs a mock file in the marker" in out.stdout.str()
