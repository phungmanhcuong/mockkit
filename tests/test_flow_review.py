"""Gemini review findings on flows; each test failed before its fix."""

import io
import json

import boto3
import pytest
import requests
from test_flow import SENT, Q, R, fake_aws, project  # noqa: F401

from mockkit import AwsMock, HttpMock, Kit, MockError, paste
from mockkit import events as ev

TOPIC = {"TopicArn": f"arn:aws:sns:{R}:1:orders", "Message": "hi"}
SNS = '{"aws": [{"service": "sns", "operation": "Publish", "response": {"MessageId": "m"}}]}'
PUB = f'''
import json
def publish():
    boto3 = __import__("boto3")
    return boto3.client("sns", region_name="{R}").publish(TopicArn="{TOPIC["TopicArn"]}", Message="hi")
SNS = json.loads({SNS!r})
'''


def test_r3_batch_messages_keep_their_ids():
    p = {"QueueUrl": Q + "pack", "Entries": [{"Id": i, "MessageBody": i} for i in "ab"]}
    (m,) = ev.sent(
        "sqs", "SendMessageBatch", p, {"Successful": [{"Id": "b", "MessageId": "m-b"}], "Failed": [{"Id": "a"}]}, R
    )
    assert m.event["Records"][0]["messageId"] == "m-b"


@pytest.mark.parametrize("body", [io.BytesIO(b"hi"), bytearray(b"hi"), b"hi", "hi"])
def test_r3_s3_size_is_the_size_of_what_was_sent(body):
    with AwsMock([{"service": "s3", "operation": "PutObject", "response": {}}]) as m:
        got = []
        m.listeners.append(got.append)
        boto3.client("s3", region_name=R).put_object(Bucket="b", Key="k", Body=body)
    assert got[0].event["Records"][0]["s3"]["object"]["size"] == 2


@pytest.mark.parametrize("body", [io.BytesIO(b"hi"), bytearray(b"hi")])
def test_r3_a_missing_stub_with_a_stream_still_says_what_is_missing(body):
    with AwsMock([]), pytest.raises(MockError, match="no stub for s3.PutObject"):
        boto3.client("s3", region_name=R).put_object(Bucket="b", Key="k", Body=body)


def test_r3_a_missing_stub_with_a_date_still_says_what_is_missing():
    from datetime import datetime

    with AwsMock([]), pytest.raises(MockError, match="no stub for events.PutEvents"):
        entry = {"Source": "s", "DetailType": "t", "Detail": "{}", "Time": datetime(2026, 1, 1)}
        boto3.client("events", region_name=R).put_events(Entries=[entry])


@pytest.mark.parametrize("name", ["S", "N", "B", "M", "L", "SS", "BOOL", "NULL"])
def test_r3_attributes_named_like_type_tags_are_kept(name):
    item = {name: "x1"}
    with AwsMock([]), pytest.raises(MockError) as e:
        boto3.resource("dynamodb", region_name=R).Table("t").put_item(Item=item)
    stub = json.loads(str(e.value).split("fill in the answer):\n", 1)[1])["aws"][0]
    assert stub["match"]["Item"] == item


@pytest.mark.parametrize(
    "text",
    [
        ' {"api_key": "s3cr3t"}',
        "https://a.test?token=s3cr3t&x=1",
        "password=s3cr3t",
        "Bearer s3cr3tabcdef",
        "Basic s3cr3tabcdef",
    ],
)
def test_r3_secrets_inside_text_are_hidden(text):
    assert "s3cr3t" not in json.dumps(paste.tidy({"v": text}))


def test_r3_ordinary_text_is_kept():
    for text in ("a token of thanks", "hello", "https://a.test/x?page=2", "the secret garden"):
        assert paste.tidy({"v": text}) == {"v": text}


@pytest.mark.parametrize("body", [[], {}, 0, False, ""])
def test_r3_an_empty_http_body_is_part_of_the_printed_stub(body):
    assert paste.http_stub("POST", "/i", {}, body)["match"] == {"json": body}
    assert "match" not in paste.http_stub("POST", "/i", {}, None)


def test_r3_an_async_handler_is_refused(project):  # noqa: F811
    r = project("""
async def h(e, c): raise RuntimeError
def test_f(story):
    story.given("q", stub=STUB)
    story.on("pack", "packs", h)
    story.when("Ann orders", app.a, 1)
""")
    r.assert_outcomes(failed=1)
    assert "💥 When packs  — MockError: the handler returned a coroutine" in r.stdout.str()


def test_r3_two_subscribers_each_get_a_first_delivery(project):  # noqa: F811
    r = project(
        PUB
        + """
@pytest.mark.parametrize("how, n", [("after", 1), ("twice", 2), ("at_once", 1)])
def test_f(story, how, n):
    got = []
    story.delivery = how
    story.given("topic", stub=SNS)
    story.on("sns:orders", "mail", lambda e, c: got.append("mail"))
    story.on("sns:orders", "bill", lambda e, c: got.append("bill"))
    story.when("Ann orders", publish)
    assert sorted(got) == ["bill"] * n + ["mail"] * n
    assert [s.text for s in story.steps if "again" not in s.text] == ["topic", "Ann orders", "mail", "bill"]

def test_manual(story):
    got = []
    story.delivery = "manual"
    story.given("topic", stub=SNS)
    story.on("sns:orders", "mail", lambda e, c: got.append("mail"))
    story.on("sns:orders", "bill", lambda e, c: got.append("bill"))
    story.when("Ann orders", publish)
    story.deliver("sns:orders")
    assert got == ["mail", "bill"]
"""
    )
    r.assert_outcomes(passed=4)


def test_r3_messages_from_a_given_are_delivered_before_the_when(project):  # noqa: F811
    r = project(
        PUB
        + """
def test_f(story):
    got = []
    story.given("topic", stub=SNS)
    story.on("sns:orders", "index", lambda e, c: got.append("index"))
    story.given("an order was published", run=publish)
    story.when("search", lambda: got.append("search"))
    assert got == ["index", "search"]
    assert story.steps[2].after == "an order was published"
"""
    )
    r.assert_outcomes(passed=1)


def test_r3_a_problem_of_the_sender_is_not_blamed_on_its_consumer(project):  # noqa: F811
    r = project("""
import requests
def test_f(story, mockkit):
    url = mockkit.url
    story.delivery = "at_once"
    story.given("q", stub=STUB)
    story.on("pack", "packs", lambda e, c: None)
    def order(): app.send("pack", x=1); requests.get(url + "/nope")
    story.when("Ann orders", order)
""")
    out = r.stdout.str()
    assert "❌ When Ann orders" in out and "❌ When packs" not in out


@pytest.mark.parametrize("raises, outcome", [('pytest.skip("s")', "skipped"), ("pytest.xfail('x')", "xfailed")])
def test_r3_skip_inside_an_at_once_handler_stops_the_sender(project, pytester, raises, outcome):  # noqa: F811
    r = project(f"""
def h(e, c): {raises}
def order(): app.send("pack", x=1); open("went_on", "w").close()
def test_f(story):
    story.delivery = "at_once"
    story.given("q", stub=STUB)
    story.on("pack", "packs", h)
    story.when("Ann orders", order)
""")
    r.assert_outcomes(**{outcome: 1})
    assert not (pytester.path / "went_on").exists()


def test_r3_zero_deliveries_are_refused_and_nothing_is_lost(project):  # noqa: F811
    r = project("""
def test_f(story):
    story.delivery = "manual"
    story.given("q", stub=STUB)
    story.on("pack", "packs", lambda e, c: None)
    story.when("Ann orders", app.a, 1)
    with pytest.raises(ValueError, match="at least 1"):
        story.deliver("pack", times=0)
    story.deliver("pack")
""")
    r.assert_outcomes(passed=1)


def test_r3_messages_sent_from_threads_are_all_delivered(project):  # noqa: F811
    r = project("""
from concurrent.futures import ThreadPoolExecutor
@pytest.mark.parametrize("how", ["after", "at_once"])
def test_f(story, how):
    got = []
    story.delivery = how
    story.given("q", stub=STUB)
    story.on("pack", "packs", lambda e, c: (__import__("time").sleep(0.005), got.append(1)))
    def order():
        import boto3
        sqs = boto3.client("sqs", region_name=app.R)
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(lambda i: sqs.send_message(QueueUrl=app.Q + "pack", MessageBody=str(i)), range(40)))
    story.when("Ann orders 40 times", order)
    assert len(got) == 40
    assert all(s.after in ("", "Ann orders 40 times") for s in story.steps), {s.after for s in story.steps}
""")
    r.assert_outcomes(passed=2)


# -- round 3, second review (stub memory, HTTP, moto) ---------------------------------------------------------------
def table(name="t"):
    return boto3.resource("dynamodb", region_name=R).Table(name)


def put(**kw):
    return {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}, **kw}


def test_r3b_one_stub_list_can_be_used_by_two_http_mocks():
    stubs = [{"path": "/x", "times": 1, "json": {}}]
    for _ in range(2):
        with HttpMock(stubs) as h:
            assert requests.get(h.url + "/x").status_code == 200
    assert set(stubs[0]) == {"path", "times", "json"}


def test_r3b_nested_and_binary_values_are_remembered_exactly():
    item = {"pk": "a", "meta": {"city": "SG", "sig": b"\x01\x02"}, "N": "north"}
    stubs = [
        put(remember={"all": "Item", "city": "Item.meta.city"}),
        {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": "${all}"}},
    ]
    with AwsMock(stubs) as m:
        table().put_item(Item=item)
        got = table().get_item(Key={"pk": "a"})["Item"]
        assert got["meta"]["sig"].value == b"\x01\x02" and got["N"] == "north" and m.memory.values["city"] == "SG"


def test_r3b_changing_an_answer_does_not_change_the_memory():
    stubs = [
        put(remember={"all": "Item"}),
        {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": {"$from": "all"}}},
    ]
    with AwsMock(stubs):
        table().put_item(Item={"pk": "a", "l": ["x"]})
        table().get_item(Key={"pk": "a"})["Item"]["l"].append("y")
        assert table().get_item(Key={"pk": "a"})["Item"]["l"] == ["x"]


def test_r3b_from_with_an_unknown_name_is_an_error():
    stub = {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": {"$from": "typo"}}}
    with AwsMock([stub]), pytest.raises(MockError, match="no stub remembers 'typo'"):
        table().get_item(Key={"pk": "a"})


@pytest.mark.parametrize(
    "match, ok",
    [
        ({"query": {"id": "${n}"}}, "?id=42"),
        ({"headers": {"X-Id": "${n}"}}, ""),
        ({"body_contains": "${n}"}, ""),
    ],
)
def test_r3b_a_remembered_number_matches_text_parts(match, ok):
    stubs = [
        {"method": "POST", "path": "/a", "remember": {"n": "json.n"}, "json": {}},
        {"method": "POST", "path": "/b", "match": match, "json": {}},
    ]
    with HttpMock(stubs) as h:
        requests.post(h.url + "/a", json={"n": 42})
        assert requests.post(h.url + "/b" + ok, headers={"X-Id": "42"}, data="n=42").status_code == 200
        assert requests.post(h.url + "/b?id=43", headers={"X-Id": "43"}, data="n=43").status_code == 501


def test_r3b_a_remembered_value_can_be_part_of_a_path():
    stubs = [
        {"method": "POST", "path": "/orders", "remember": {"oid": "json.id"}, "json": {}},
        {"path": "/orders/${oid}", "json": {"ok": True}},
    ]
    with HttpMock(stubs) as h:
        assert requests.get(h.url + "/orders/o-1").status_code == 501
        requests.post(h.url + "/orders", json={"id": "o-1"})
        assert requests.get(h.url + "/orders/o-1").status_code == 200
        assert requests.get(h.url + "/orders/o-2").status_code == 501


def test_r3b_numbers_and_bytes_from_dynamodb_fit_json():
    from decimal import Decimal

    kit = Kit(strict=False)
    kit.load_doc(
        {
            "aws": [
                put(remember={"price": "Item.price", "sig": "Item.sig"}),
                {
                    "service": "sqs",
                    "operation": "SendMessage",
                    "match": {"MessageBody": {"$json": {"price": "${price}"}}},
                    "response": SENT,
                },
            ],
            "http": [{"path": "/p", "json": {"price": "${price}", "sig": "${sig}"}}],
        }
    )
    with kit:
        table().put_item(Item={"pk": "a", "price": Decimal("19.99"), "sig": b"\x01"})
        boto3.client("sqs", region_name=R).send_message(QueueUrl=Q + "x", MessageBody='{"price": 19.99}')
        assert requests.get(kit.url + "/p").json() == {"price": 19.99, "sig": "AQ=="}


def test_r3b_an_answer_uses_what_was_known_when_the_call_matched():
    import threading

    stubs = [
        {"method": "POST", "path": "/set", "remember": {"v": "json.v"}, "json": {}},
        {"path": "/slow", "delay": 0.3, "json": {"v": "${v}"}},
    ]
    with HttpMock(stubs) as h:
        url, got = h.url, []
        requests.post(url + "/set", json={"v": 1})
        t = threading.Thread(target=lambda: got.append(requests.get(url + "/slow").json()))
        t.start()
        __import__("time").sleep(0.1)
        requests.post(url + "/set", json={"v": 2})
        t.join()
    assert got == [{"v": 1}]


def test_r3b_moto_tables_take_number_keys_and_floats_and_skip_user_stubs():
    from decimal import Decimal

    kit = Kit(moto=["dynamodb"], strict=False)
    kit.aws.add([put()])
    with kit:
        kit.table("t", {"id": 7, "price": 1.5}, key="id")
        assert kit.aws.calls == [] and kit.aws.entries[0]["_used"] == 0
        assert table().get_item(Key={"id": 7})["Item"] == {"id": 7, "price": Decimal("1.5")}


def test_r3b_a_handler_error_is_still_known_after_the_server_stopped():
    with HttpMock([{"path": "/x", "remember": {"a": "json.nope"}, "json": {}}]) as h:
        requests.get(h.url + "/x")
    with pytest.raises(MockError, match="handler failed"):
        h.raise_handler_errors()


def test_r3b_a_call_that_fails_in_remember_is_not_counted_as_answered():
    with AwsMock([put(remember={"a": "Item.nope"})]) as m:
        with pytest.raises(MockError):
            table().put_item(Item={"pk": "a"})
        assert m.unused()


def test_r3b_one_client_is_given_the_moto_hook_once(monkeypatch):
    import moto.core.models as mm

    seen = []
    monkeypatch.setattr(mm, "patch_client", lambda c: seen.append(c))
    with Kit(moto=["dynamodb"]) as kit:
        t = kit.table("t", {"pk": "a"})
        before = len(seen)
        for _ in range(5):
            t.get_item(Key={"pk": "a"})
    assert len(seen) - before <= 1


# -- round 4 ----------------------------------------------------------------------------------------------------------
def test_r4_a_consumer_that_fails_after_a_given_is_the_step_shown(project):  # noqa: F811
    r = project("""
def test_f(story):
    story.given("q", stub=STUB)
    story.on("pack", "packs", lambda e, c: 1 / 0)
    story.given("an order was sent", run=lambda: app.send("pack", x=1))
""")
    out = r.stdout.str()
    assert "✅ Given an order was sent" in out and "💥 When packs" in out and "Given failed" not in out


def test_r4_an_earlier_error_is_shown_before_a_missing_message(project):  # noqa: F811
    r = project("""
def test_f(story):
    story.delivery = "manual"
    story.on("pack", "packs", lambda e, c: None)
    story.when("Ann orders", lambda: 1 / 0)
    story.deliver("pack")
""")
    assert "ZeroDivisionError" in r.stdout.str() and "are waiting" not in r.stdout.str()


def test_r4_two_threads_cannot_give_one_name_two_values():
    import threading
    import time

    from mockkit import memory

    class Slow(dict):
        def get(self, *a):
            v = super().get(*a)
            time.sleep(0.002)
            return v

    def bind(mem, gate, errors, text):
        gate.wait()
        try:
            mem.bind({"$regex": "(?P<id>.+)"}, text, "s")
        except MockError as e:
            errors.append(e)

    for _ in range(20):
        mem, gate, errors = memory.Memory(), threading.Barrier(2), []
        mem.values = Slow()
        ts = [threading.Thread(target=bind, args=(mem, gate, errors, x)) for x in "ab"]
        for x in ts:
            x.start()
        for x in ts:
            x.join()
        assert len(errors) == 1


def test_r4_an_expected_error_read_through_value_leaves_the_when_passed(project):  # noqa: F811
    r = project("""
def test_f(story):
    got = story.when("Ann orders", lambda: 1 / 0)
    with story.then("it is refused"):
        with pytest.raises(ZeroDivisionError):
            got.value
    assert [s.status for s in story.steps] == ["passed", "passed"]
""")
    r.assert_outcomes(passed=1)


def test_r4_odd_numbers_and_mixed_sets_become_json_text_or_numbers():
    from decimal import Decimal

    from mockkit.memory import jsonable

    assert jsonable(Decimal("Infinity")) == float("inf")
    assert sorted(jsonable({1, "a"}), key=str) == [1, "a"]
    assert jsonable(Decimal("NaN")) != jsonable(Decimal("NaN"))


def test_r4_a_given_that_calls_pytest_fail_is_marked(project):  # noqa: F811
    r = project("""
def test_f(story):
    story.given("setup", run=lambda: pytest.fail("boom"))
""")
    assert "💥 Given setup" in r.stdout.str() or "❌ Given setup" in r.stdout.str()


def test_r4_an_async_run_in_a_given_is_refused(project):  # noqa: F811
    r = project("""
async def seed(): pass
def test_f(story):
    story.given("setup", run=seed)
""")
    assert "run= returned a coroutine" in r.stdout.str()


def test_r4_remember_keeps_the_latest_value():
    stubs = [
        put(remember={"all": "Item"}),
        {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": "${all}"}},
    ]
    with AwsMock(stubs):
        for v in (1, 2):
            table().put_item(Item={"pk": "a", "v": v})
        assert table().get_item(Key={"pk": "a"})["Item"]["v"] == 2


def test_r4_moto_buckets_and_topics_start_the_next_step(project):  # noqa: F811
    r = project("""
import boto3
@pytest.mark.parametrize("how", ["after", "at_once"])
@pytest.mark.mockkit(moto=["s3", "sns", "dynamodb"])
def test_f(story, mockkit, how):
    story.delivery = how
    mockkit.bucket("invoices")
    arn = mockkit.topic("paid")
    rows = mockkit.table("rows")
    def on_upload(event, context):
        rows.put_item(Item={"pk": event["Records"][0]["s3"]["object"]["key"]})
        boto3.client("sns", region_name=app.R).publish(TopicArn=arn, Message="paid")
    got = []
    story.on("s3:invoices", "the invoice is stored", on_upload)
    story.on("sns:paid", "the customer is told", lambda e, c: got.append(e["Records"][0]["Sns"]["Message"]))
    s3 = boto3.client("s3", region_name=app.R)
    story.when("an invoice is uploaded", s3.put_object, Bucket="invoices", Key="a.pdf", Body=b"x")
    with story.then("it is stored and the customer is told"):
        assert rows.get_item(Key={"pk": "a.pdf"})["Item"] and got == ["paid"]
""")
    r.assert_outcomes(passed=2)


# -- round 5 ----------------------------------------------------------------------------------------------------------
def test_r5_each_thread_gets_the_value_of_its_own_call(monkeypatch):
    import threading
    import time

    stub = {
        "service": "dynamodb",
        "operation": "UpdateItem",
        "plain": True,
        "remember": {"id": "Key.pk"},
        "response": {"Attributes": {"pk": "${id}"}},
    }
    old = AwsMock._build

    def slow(self, *a):
        time.sleep(0.01)
        return old(self, *a)

    monkeypatch.setattr(AwsMock, "_build", slow)
    wrong = []
    with AwsMock([stub]):
        client = table()
        go = threading.Barrier(4)

        def call(pk):
            go.wait()
            got = client.update_item(Key={"pk": pk}, ReturnValues="ALL_NEW")["Attributes"]["pk"]
            if got != pk:
                wrong.append((pk, got))

        ts = [threading.Thread(target=call, args=(f"p{i}",)) for i in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    assert wrong == []


def test_r5_preparing_inside_preparing_stays_preparing():
    from mockkit.aws import SETUP
    from mockkit.moto_backend import setup

    with setup():
        with setup():
            pass
        assert SETUP.on is True
    assert SETUP.on is False


def test_r5_a_client_made_before_moto_is_hooked_while_preparing():
    import subprocess
    import sys

    code = f"""
import boto3, socket
old = boto3.resource("dynamodb", region_name="{R}", aws_access_key_id="t", aws_secret_access_key="t")
def no(*a, **k): raise AssertionError("network")
socket.getaddrinfo = no
from mockkit import Kit
from mockkit.moto_backend import setup
with Kit(moto=["dynamodb"]) as kit:
    kit.table("orders", region="{R}")
    with setup():
        old.Table("orders").put_item(Item={{"pk": "o-1"}})
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-600:]


def test_r5_the_event_id_is_the_one_the_sender_was_given():
    entry = {"Source": "s", "DetailType": "T", "Detail": "{}"}
    (m,) = ev.sent("events", "PutEvents", {"Entries": [entry]}, {"Entries": [{"EventId": "evt-9"}]}, R)
    assert m.event["id"] == "evt-9"


# -- round 6 ----------------------------------------------------------------------------------------------------------
def test_r6_calls_are_listed_while_recording(monkeypatch):
    from botocore.awsrequest import AWSResponse
    from botocore.endpoint import Endpoint

    monkeypatch.setattr(
        Endpoint,
        "make_request",
        lambda *a, **k: (AWSResponse("u", 200, {}, None), {"QueueUrls": [], "ResponseMetadata": {}}),
    )
    with AwsMock(record=True) as m:
        boto3.client("sqs", region_name=R).list_queues()
    assert [c["operation"] for c in m.calls] == ["ListQueues"] and len(m.recorded) == 1


def test_r6_a_name_inside_json_bytes_is_remembered():
    stub = {
        "service": "lambda",
        "operation": "Invoke",
        "match": {"Payload": {"$json": {"id": {"$regex": "^(?P<oid>o-[0-9]+)$"}}}},
        "response": {},
    }
    with AwsMock([stub]) as m:
        boto3.client("lambda", region_name=R).invoke(FunctionName="f", Payload=b'{"id": "o-1"}')
    assert m.memory.values == {"oid": "o-1"}


def test_r6_an_unfinished_response_file_does_not_load(tmp_path):
    (tmp_path / "r.json").write_text('{"id": {"$todo": "fill"}}')
    (tmp_path / "m.json").write_text('{"http": [{"path": "/x", "response_file": "r.json"}]}')
    with pytest.raises(MockError, match=r"\$todo"):
        Kit("m.json", base=tmp_path)
    (tmp_path / "m.json").write_text('{"http": [{"path": "/x", "response_file": "r.json", "merge": {"id": 1}}]}')
    Kit("m.json", base=tmp_path)


def test_r6_text_that_is_not_json_is_not_null():
    from mockkit.spec import matches

    assert not matches({"$json": None}, "not-json")
    assert matches({"$json": None}, "null")


def test_r6_a_list_in_a_response_file_stays_a_list(tmp_path):
    (tmp_path / "r.json").write_text('[{"id": 1}]')
    (tmp_path / "m.json").write_text('{"http": [{"path": "/x", "response_file": "r.json"}]}')
    with Kit("m.json", base=tmp_path) as kit:
        assert requests.get(kit.url + "/x").json() == [{"id": 1}]


def test_r6_http_stubs_loaded_inside_the_kit_are_served():
    with Kit() as kit:
        kit.load_doc({"http": [{"path": "/x", "json": {"ok": True}}]})
        assert requests.get(kit.url + "/x").json() == {"ok": True}


# -- round 7 ----------------------------------------------------------------------------------------------------------
def test_r7_a_fault_waits_for_its_delay():
    import time

    with HttpMock([{"path": "/x", "delay": 0.3, "fault": "connection_reset"}]) as h:
        start = time.monotonic()
        with pytest.raises(requests.exceptions.ConnectionError):
            requests.get(h.url + "/x")
        assert time.monotonic() - start >= 0.3


def test_r7_a_fifo_topic_can_be_created():
    with Kit(moto=["sns"]) as kit:
        arn = kit.topic("orders.fifo")
        got = boto3.client("sns", region_name=R).get_topic_attributes(TopicArn=arn)["Attributes"]
    assert got["FifoTopic"] == "true"
