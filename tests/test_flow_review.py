"""Gemini review findings on flows; each test failed before its fix."""

import io
import json

import boto3
import pytest
from test_flow import SENT, Q, R, fake_aws, project  # noqa: F401

from mockkit import AwsMock, MockError, paste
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
