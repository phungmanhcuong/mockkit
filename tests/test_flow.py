"""Flows A -> B -> C: stub memory, deliveries, messages, moto, paste-ready stubs, the schema file."""

import hashlib
import json
import re
from pathlib import Path

import boto3
import jsonschema
import pytest
import requests

from mockkit import AwsMock, HttpMock, Kit, MockError
from mockkit import events as ev
from mockkit.cli import main
from mockkit.spec import AWS_KEYS, HTTP_KEYS, TOP_KEYS

R = "ap-southeast-1"
Q = f"https://sqs.{R}.amazonaws.com/123456789012/"
ROOT = Path(__file__).resolve().parent.parent
SENT = {"MessageId": "m-1"}


@pytest.fixture(autouse=True)
def fake_aws(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", R)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def orders():
    return boto3.resource("dynamodb", region_name=R).Table("orders")


def ddb(op, **kw):
    return {"service": "dynamodb", "operation": op, "plain": True, **kw}


PUT = ddb(
    "PutItem",
    match={"Item": {"pk": {"$regex": "^ORDER#(?P<oid>o-[0-9]+)$"}}},
    remember={"order": "Item"},
    response={},
)
GET = ddb("GetItem", match={"Key": {"pk": "ORDER#${oid}"}}, response={"Item": "${order}"})


# -- stub memory ------------------------------------------------------------------------------------------------
def test_a_stored_item_is_given_to_the_next_step_exactly():
    from decimal import Decimal

    item = {
        "pk": "ORDER#o-7",
        "n": Decimal("12.50"),
        "tags": {"a", "b"},
        "ok": True,
        "none": None,
        "l": [1, {"x": "y"}],
    }
    with AwsMock([PUT, GET]):
        orders().put_item(Item=item)
        assert orders().get_item(Key={"pk": "ORDER#o-7"})["Item"] == item


def test_reading_another_key_than_the_one_stored_does_not_match():
    with AwsMock([PUT, GET]):
        orders().put_item(Item={"pk": "ORDER#o-7"})
        with pytest.raises(MockError, match="stub wants 'ORDER#o-7', request has 'ORDER#o-8'"):
            orders().get_item(Key={"pk": "ORDER#o-8"})


def test_reading_before_anything_is_stored_says_so():
    with AwsMock([PUT, GET]), pytest.raises(MockError, match=r"needs \$\{oid\}, which no earlier call has set"):
        orders().get_item(Key={"pk": "ORDER#o-7"})


def test_from_changes_some_keys_of_what_was_stored():
    stub = ddb("UpdateItem", response={"Attributes": {"$from": "order", "status": "SHIPPED"}})
    with AwsMock([PUT, stub]):
        orders().put_item(Item={"pk": "ORDER#o-7", "qty": 2, "status": "PLACED"})
        got = orders().update_item(Key={"pk": "x"}, ReturnValues="ALL_NEW")["Attributes"]
    assert got == {"pk": "ORDER#o-7", "qty": 2, "status": "SHIPPED"}


def test_one_name_holds_one_value():
    with AwsMock([PUT]):
        orders().put_item(Item={"pk": "ORDER#o-1"})
        with pytest.raises(MockError, match="'oid' is already 'o-1'.*would become 'o-2'.*use moto"):
            orders().put_item(Item={"pk": "ORDER#o-2"})


def test_memory_is_shared_by_aws_and_http_stubs():
    kit = Kit(strict=False)
    kit.load_doc(
        {
            "aws": [{**PUT, "remember": {"order": "Item", "total": "Item.total"}}],
            "http": [
                {
                    "method": "POST",
                    "path": "/labels",
                    "match": {"json": {"id": "${oid}", "cents": "${total}"}},
                    "json": {"for": "${oid}", "cents": "${total}", "note": "order ${oid}"},
                }
            ],
        }
    )
    with kit:
        orders().put_item(Item={"pk": "ORDER#o-7", "total": 6300})
        assert requests.post(kit.url + "/labels", json={"id": "o-8", "cents": 6300}).status_code == 501
        r = requests.post(kit.url + "/labels", json={"id": "o-7", "cents": 6300})
    assert r.json() == {"for": "o-7", "cents": 6300, "note": "order o-7"}


def test_http_can_remember_for_aws():
    kit = Kit(strict=False)
    kit.load_doc(
        {
            "http": [{"method": "POST", "path": "/a", "remember": {"oid": "json.id"}, "json": {}}],
            "aws": [ddb("GetItem", match={"Key": {"pk": "${oid}"}}, response={})],
        }
    )
    with kit:
        requests.post(kit.url + "/a", json={"id": "o-1"})
        orders().get_item(Key={"pk": "o-1"})
        with kit.expect_no_stub(), pytest.raises(MockError):
            orders().get_item(Key={"pk": "o-2"})


def test_json_text_is_matched_as_json_and_read_by_remember():
    stub = {
        "service": "sqs",
        "operation": "SendMessage",
        "match": {"MessageBody": {"$json": {"id": {"$regex": "^(?P<oid>o-.)$"}}}},
        "remember": {"grams": "MessageBody.grams"},
        "response": SENT,
    }
    with AwsMock([stub]) as m:
        sqs = boto3.client("sqs", region_name=R)
        sqs.send_message(QueueUrl=Q + "pack", MessageBody='{"grams": 5, "id": "o-1", "extra": 1}')
        assert (m.memory.values["oid"], m.memory.values["grams"]) == ("o-1", 5)
        with pytest.raises(MockError, match=r"MessageBody\.\$json\.id"):
            sqs.send_message(QueueUrl=Q + "pack", MessageBody='{"id": 3}')


def test_dollar_text_stays_text_when_nothing_remembers_that_name():
    stub = ddb("GetItem", response={"Item": {"t": "${price} off", "u": "${oid}"}})
    with AwsMock([stub]):
        assert orders().get_item(Key={"pk": "x"})["Item"] == {"t": "${price} off", "u": "${oid}"}


@pytest.mark.parametrize("bad", [{"a": 1}, {"a": ""}, "x", ["Item"]])
def test_remember_is_checked_on_load(bad):
    with pytest.raises(MockError, match="`remember` maps names to paths"):
        AwsMock([{**PUT, "remember": bad}])


def test_a_remember_path_that_is_not_in_the_request_says_which_part():
    with AwsMock([{**PUT, "remember": {"x": "Item.nope"}}]), pytest.raises(MockError, match="no 'nope' in the request"):
        orders().put_item(Item={"pk": "ORDER#o-7"})


def test_memory_starts_empty_in_every_kit():
    for oid in ("o-1", "o-2"):
        with AwsMock([PUT, GET]):
            orders().put_item(Item={"pk": f"ORDER#{oid}"})


# -- messages: compared with the sample events AWS publishes ------------------------------------------------------
def sample(name):
    return json.loads((ROOT / "tests/aws_samples" / name).read_text().replace("{{{", "").replace("}}}", ""))


def shape(v, skip=()):
    if isinstance(v, dict):
        return {k: shape(x) for k, x in v.items() if k not in skip}
    return [shape(x) for x in v[:1]] if isinstance(v, list) else type(v).__name__


def one(service, op, params, answer=None):
    (m,) = ev.sent(service, op, params, answer or {}, R)
    return m


def test_sqs_event_has_the_fields_and_types_of_the_aws_sample():
    m = one("sqs", "SendMessage", {"QueueUrl": Q + "pack", "MessageBody": '{"a": 1}'}, SENT)
    assert shape(m.event) == shape(sample("Sqs.json"))
    record = m.deliver()["Records"][0]
    assert record["body"] == '{"a": 1}'  # text, not a dict
    assert record["md5OfBody"] == hashlib.md5(b'{"a": 1}').hexdigest()
    assert record["eventSourceARN"] == f"arn:aws:sqs:{R}:123456789012:pack"
    assert m.deliver()["Records"][0]["attributes"]["ApproximateReceiveCount"] == "2"


def test_sns_event_has_the_fields_and_types_of_the_aws_sample():
    p = {
        "TopicArn": f"arn:aws:sns:{R}:1:orders",
        "Message": "hi",
        "Subject": "s",
        "MessageAttributes": {
            "Test": {"DataType": "String", "StringValue": "x"},
            "TestBinary": {"DataType": "Binary", "BinaryValue": b"x"},
        },
    }
    m = one("sns", "Publish", p, SENT)
    assert shape(m.event) == shape(sample("Sns.json"))
    assert m.source == "sns:orders"


def test_s3_event_has_the_fields_and_types_of_the_aws_sample():
    m = one("s3", "PutObject", {"Bucket": "b", "Key": "in/red flower.jpg", "Body": b"123"})
    assert shape(m.event) == shape(sample("S3Put.json"))
    assert m.event["Records"][0]["s3"]["object"]["key"] == "in/red+flower.jpg"
    assert m.event["Records"][0]["s3"]["object"]["size"] == 3


def test_eventbridge_event_has_the_fields_and_types_of_the_aws_sample():
    entry = {"Source": "shop", "DetailType": "OrderPlaced", "Detail": '{"id": 1}', "Resources": ["r"]}
    m = one("events", "PutEvents", {"Entries": [entry]}, {"Entries": [{"EventId": "e"}]})
    assert shape(m.event, skip=("version", "detail")) == shape(sample("ScheduledEvent.json"), skip=("detail",))
    assert m.event["detail"] == {"id": 1}  # an object, not text


def test_a_message_the_service_refused_is_not_delivered():
    p = {"QueueUrl": Q + "pack", "Entries": [{"Id": i, "MessageBody": i} for i in ("a", "b")]}
    assert [m.preview for m in ev.sent("sqs", "SendMessageBatch", p, {"Failed": [{"Id": "a"}]}, R)] == ["b"]
    entry = {"Source": "s", "DetailType": "T", "Detail": "{}"}
    assert ev.sent("events", "PutEvents", {"Entries": [entry]}, {"Entries": [{"ErrorCode": "x"}]}, R) == []


def test_sns_with_one_text_per_protocol_gives_the_lambda_one():
    p = {"TopicArn": "a:b", "MessageStructure": "json", "Message": '{"default": "d", "lambda": "l"}'}
    assert one("sns", "Publish", p).event["Records"][0]["Sns"]["Message"] == "l"


@pytest.mark.parametrize(
    "wanted, source, yes",
    [
        ("pack", "sqs:pack", True),
        ("pack", "sqs:pack2", False),
        ("sns:orders", "sns:orders", True),
        ("events:default", "events:default/OrderPlaced", True),
        ("events:default/OrderPlaced", "events:default/OrderLost", False),
        ("events:def", "events:default/OrderPlaced", False),
        ("s3:b", "s3:b/in/x", True),
        ("s3:b", "s3:bb/in/x", False),
        ("s3:b/in/", "s3:b/in/x", True),
        ("s3:b/in/", "s3:b/out/x", False),
    ],
)
def test_which_messages_a_consumer_gets(wanted, source, yes):
    assert ev.listens(wanted, source) is yes


# -- deliveries (through pytest, as a user sees them) ---------------------------------------------------------------
APP = f'''
import json, boto3
R = "{R}"; Q = "{Q}"
LOG = []
def send(q, **body): boto3.client("sqs", region_name=R).send_message(QueueUrl=Q + q, MessageBody=json.dumps(body))
def a(x): LOG.append("a1"); send("pack", x=x); LOG.append("a2"); return "ordered"
def a_safe(x):
    try: return a(x)
    except Exception: return "hidden"
def a_fails(x): send("pack", x=x); raise ValueError("a broke after sending")
def b(event, context):
    x = json.loads(event["Records"][0]["body"])["x"]; LOG.append(f"b{{x}}")
    if x == 13: raise KeyError("total_cents")
    send("ship", x=x)
def c(event, context): LOG.append("c")
def loop(event, context): send("pack", x=1)
'''
STUB = {"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]}
SET = f"""
import flow_app as app, pytest
STUB = {STUB!r}
@pytest.fixture(autouse=True)
def fresh(): app.LOG.clear()
def flow(story):
    story.given("queues accept messages", stub=STUB)
    story.on("pack", "the warehouse packs", app.b)
    story.on("ship", "the parcel ships", app.c)
"""


@pytest.fixture
def project(pytester, monkeypatch):
    pytester.makepyfile(flow_app=APP)
    monkeypatch.syspath_prepend(pytester.path)
    pytester.makeini("[pytest]\nfilterwarnings = error")

    def run(body, *args):
        pytester.makepyfile(test_it=SET + body)
        return pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider", *args)

    return run


@pytest.mark.parametrize(
    "how, log",
    [
        ("after", ["a1", "a2", "b1", "c"]),
        ("at_once", ["a1", "b1", "c", "a2"]),
        ("twice", ["a1", "a2", "b1", "b1", "c", "c", "c", "c"]),
    ],
)
def test_when_messages_reach_their_consumer(project, how, log):
    r = project(f"""
def test_f(story):
    story.delivery = {how!r}
    flow(story)
    got = story.when("Ann orders", app.a, 1)
    with story.then("she is served"):
        assert got.value == "ordered"
    assert app.LOG == {log!r}
""")
    r.assert_outcomes(passed=1)


@pytest.mark.parametrize("how", ["after", "at_once"])
def test_a_broken_link_names_consumer_producer_and_message(project, how):
    r = project(f"""
def test_f(story):
    story.delivery = {how!r}
    flow(story)
    story.when("Ann orders", app.a_safe, 13)
""")
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*KeyError*total_cents*"])
    r.stdout.fnmatch_lines(["💥 When the warehouse packs  — KeyError: 'total_cents'", "   after: Ann orders"])
    assert re.search(r"message from 'Ann orders': \{\"x\": 13\}", r.stdout.str()) or not hasattr(KeyError(), "add_note")


def test_messages_sent_before_an_error_are_still_delivered(project):
    r = project("""
def test_f(story):
    flow(story)
    got = story.when("Ann orders", app.a_fails, 1)
    with story.then("she sees the error"):
        assert got.raised(ValueError)
    assert app.LOG == ["b1", "c"]
""")
    r.assert_outcomes(passed=1)


def test_with_block_delivers_too(project):
    r = project("""
def test_f(story):
    flow(story)
    with story.when("Ann orders") as got:
        got.value = app.a(1)
    assert app.LOG == ["a1", "a2", "b1", "c"]
""")
    r.assert_outcomes(passed=1)


def test_manual_delivery_lets_a_test_act_in_between_and_check_an_error(project):
    r = project("""
def test_f(story):
    story.delivery = "manual"
    flow(story)
    story.when("Ann orders", app.a, 1)
    assert app.LOG == ["a1", "a2"]
    story.deliver("pack")
    story.deliver("ship")
    assert app.LOG == ["a1", "a2", "b1", "c"]

def test_error(story):
    story.delivery = "manual"
    story.given("queues accept messages", stub=STUB)
    story.on("pack", "the warehouse packs", app.b)
    story.when("Ann orders", app.a, 13)
    got = story.deliver("pack")
    with story.then("packing fails"):
        assert got.raised(KeyError)
""")
    r.assert_outcomes(passed=2)


def test_manual_errors_nobody_checks_and_wrong_counts_fail(project):
    r = project("""
def test_unchecked(story):
    story.delivery = "manual"
    story.given("q", stub=STUB)
    story.on("pack", "packs", app.b)
    story.when("Ann orders", app.a, 13)
    story.deliver("pack")

def test_none_waiting(story):
    story.delivery = "manual"
    story.given("q", stub=STUB)
    story.on("pack", "packs", app.b)
    story.deliver("pack")
""")
    out = r.stdout.str()
    assert "0 messages from 'pack' are waiting, expected 1" in out
    assert "raised, and no Then checked it" in out


def test_a_consumer_nothing_reached_and_a_message_left_behind_fail(project):
    r = project("""
def test_not_reached(story):
    flow(story)
    story.on("lost", "the lost step", app.c)
    story.when("Ann orders", app.a, 1)

def test_left_behind(story):
    story.delivery = "manual"
    flow(story)
    story.when("Ann orders", app.a, 1)
    story.deliver("pack")
""")
    out = r.stdout.str()
    assert "no message from 'sqs:lost' reached: the lost step" in out
    assert "a message from 'sqs:ship' was never delivered (sent in: the warehouse packs)" in out


def test_a_flow_that_sends_itself_messages_for_ever_stops(project):
    r = project("""
@pytest.mark.parametrize("how", ["after", "at_once"])
def test_f(story, how):
    story.delivery = how
    story.given("q", stub=STUB)
    story.on("pack", "packs", app.loop)
    story.when("Ann orders", app.a, 1)
""")
    r.assert_outcomes(failed=2)
    assert "more than 50 deliveries" in r.stdout.str()


def test_wrong_use_is_refused(project):
    r = project("""
def test_f(story):
    story.on("pack", "x", app.b)
    with pytest.raises(TypeError, match="already has one"):
        story.on("sqs:pack", "y", app.c)
    with pytest.raises(TypeError, match="queue name"):
        story.on("kinesis:x", "y", app.c)
    with pytest.raises(ValueError, match="after, at_once, twice, manual"):
        story.delivery = "soon"
    story._consumers.clear()
""")
    r.assert_outcomes(passed=1)


def test_the_document_shows_the_links(project, pytester):
    project(
        '''
def test_f(story):
    """An order ships."""
    flow(story)
    story.when("Ann orders", app.a, 1)
''',
        "--mockkit-stories=s.md",
    )
    text = (pytester.path / "s.md").read_text()
    assert "- **When** the warehouse packs *(after: Ann orders)*" in text
    assert "- **When** the parcel ships *(after: the warehouse packs)*" in text


# -- moto -----------------------------------------------------------------------------------------------------------
def test_moto_answers_named_services_and_stubs_still_come_first():
    kit = Kit(moto=["dynamodb"], strict=True)
    with kit:
        kit.table("orders", {"pk": "o-1", "qty": 3})
        kit.aws.add(
            [{"service": "dynamodb", "operation": "GetItem", "times": 1, "error": {"code": "ThrottlingException"}}]
        )
        assert orders().get_item(Key={"pk": "o-1"})["Item"]["qty"] == 3  # throttled once, retried, then moto
        assert [c["operation"] for c in kit.aws.calls].count("GetItem") == 2


def test_a_service_not_named_stays_strict():
    with (
        Kit(moto=["dynamodb"]) as kit,
        kit.expect_no_stub(),
        pytest.raises(MockError, match="no stub for sqs.CreateQueue"),
    ):
        boto3.client("sqs", region_name=R).create_queue(QueueName="q")


def test_a_client_made_before_moto_never_reaches_real_aws():
    import subprocess
    import sys

    code = f"""
import boto3, socket
old = boto3.resource("dynamodb", region_name="{R}", aws_access_key_id="t", aws_secret_access_key="t")
def no(*a, **k): raise AssertionError("network")
socket.getaddrinfo = no
from mockkit import Kit
with Kit(moto=["dynamodb"]) as kit:
    kit.table("orders", {{"pk": "o-1"}}, region="{R}")
    assert old.Table("orders").get_item(Key={{"pk": "o-1"}})["Item"] == {{"pk": "o-1"}}
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]


def test_moto_is_stopped_and_misuse_is_refused():
    with Kit(moto=["dynamodb"]) as kit:
        kit.table("orders")
    with pytest.raises(MockError, match="needs moto for dynamodb"):
        kit.table("orders")
    with pytest.raises(MockError, match="takes a list"):
        Kit(moto="dynamodb")
    with pytest.raises(MockError, match="record"):
        Kit(moto=["dynamodb"], record=True)
    with Kit(moto=["dynamodb"]) as kit:
        kit.table("orders")  # a fresh, empty moto


def test_missing_moto_says_what_to_install(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "moto", None)
    with pytest.raises(MockError, match=r"mockkit\[moto\]"):
        Kit(moto=["sqs"]).__enter__()


# -- paste-ready stubs ----------------------------------------------------------------------------------------------
def pasted(err):
    return json.loads(str(err.value).split("fill in the answer):\n", 1)[1])


def test_a_missing_stub_is_printed_and_cannot_be_used_unfinished():
    with AwsMock([]), pytest.raises(MockError) as e:
        orders().get_item(Key={"pk": "SKU#kettle"})
    doc = pasted(e)
    (stub,) = doc["aws"]
    assert stub["match"] == {"TableName": "orders", "Key": {"pk": "SKU#kettle"}} and stub["plain"] is True
    with pytest.raises(MockError, match=r"\$todo"):
        Kit().load_doc(doc)
    stub["response"] = {"Item": {"pk": "SKU#kettle", "qty": 1}}
    with AwsMock([stub]):
        assert orders().get_item(Key={"pk": "SKU#kettle"})["Item"]["qty"] == 1


def test_no_stub_is_suggested_when_one_exists_but_differs():
    with AwsMock([ddb("GetItem", match={"Key": {"pk": "a"}}, response={})]), pytest.raises(MockError) as e:
        orders().get_item(Key={"pk": "b"})
    assert "a stub to start from" not in str(e.value)


def test_secrets_long_text_and_random_ids_are_not_copied():
    with AwsMock([]), pytest.raises(MockError) as e:
        boto3.client("secretsmanager", region_name=R).put_secret_value(SecretId="db", SecretString="hunter2hunter2")
    assert "hunter2" not in json.dumps(pasted(e))
    with AwsMock([]), pytest.raises(MockError) as e:
        boto3.client("sqs", region_name=R).send_message(
            QueueUrl=Q + "x",
            MessageBody="o-3f2a9c1b",
            MessageAttributes={"api_key": {"DataType": "String", "StringValue": "k1"}},
        )
    match = pasted(e)["aws"][0]["match"]
    assert match["MessageBody"] == {"$regex": "^o\\-[0-9a-f]{8}$"} and "k1" not in json.dumps(match)
    with AwsMock([]), pytest.raises(MockError) as e:
        boto3.client("s3", region_name=R).put_object(Bucket="b", Key="k", Body=b"%PDF" * 5000)
    assert len(str(e.value)) < 30000 and "%PDF" not in json.dumps(pasted(e))


@pytest.mark.parametrize(
    "item",
    [
        {"pk": "x", "long": ["a" * 900, "b"]},
        {"pk": "x", "t": {"password": {"a": ["p4ss"]}}},
        {"pk": "x", "s": {"a", "b"}},
    ],
)
def test_a_printed_stub_matches_the_call_it_was_made_from(item):
    with AwsMock([]), pytest.raises(MockError) as e:
        orders().put_item(Item=item)
    (stub,) = pasted(e)["aws"]
    assert "p4ss" not in json.dumps(stub)
    with AwsMock([{**stub, "response": {}}]):
        orders().put_item(Item=item)


def test_an_http_call_without_a_stub_is_printed_at_the_end():
    kit = Kit()
    kit.http.start()
    with pytest.raises(MockError) as e, kit:
        requests.post(kit.url + "/v1/labels?x=1", json={"id": "o-1", "token": "t0k"})
    (stub,) = pasted(e)["http"]
    assert stub["match"] == {"query": {"x": "1"}, "json": {"id": "o-1", "token": {"$exists": True}}}
    assert "t0k" not in str(e.value).split("a stub to start")[1]


# -- schema ---------------------------------------------------------------------------------------------------------
def test_the_schema_lists_exactly_the_keys_mockkit_accepts_and_fits_every_example(capsys):
    assert main(["schema"]) == 0
    schema = json.loads(capsys.readouterr().out)
    jsonschema.Draft7Validator.check_schema(schema)
    props = schema["properties"]
    assert set(props) == TOP_KEYS
    assert set(props["aws"]["items"]["properties"]) == AWS_KEYS
    assert set(props["http"]["items"]["properties"]) == HTTP_KEYS
    files = [f for f in (ROOT / "examples").rglob("*.json") if "mocks" in f.parts]
    assert len(files) > 20
    for f in files:
        jsonschema.validate(json.loads(f.read_text()), schema, cls=jsonschema.Draft7Validator)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"aws": [{"service": "s3", "operation": "x", "respone": {}}]}, schema)


def test_http_mock_alone_has_its_own_memory():
    with HttpMock([{"method": "POST", "path": "/a", "remember": {"x": "json.x"}, "json": {"x": "${x}"}}]) as h:
        assert requests.post(h.url + "/a", json={"x": 3}).json() == {"x": 3}
