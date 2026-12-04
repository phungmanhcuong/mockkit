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
