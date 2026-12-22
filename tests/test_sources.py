"""Roadmap 4.4 (design F): every event builder has the fields and types of an AWS sample, and `mockkit.invoke` gives
the answer AWS makes of the handler's answer. Samples and their pages: tests/aws_samples/README.md."""

import base64
import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from mockkit import Kit, MockError, sources
from mockkit.clock import Clock
from mockkit.sources import Change

ROOT = Path(__file__).resolve().parent.parent
FREE = {  # maps whose keys are the caller's, not AWS's
    "headers",
    "multiValueHeaders",
    "queryStringParameters",
    "multiValueQueryStringParameters",
    "pathParameters",
    "stageVariables",
    "claims",
}


@pytest.fixture(autouse=True)
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")


def sample(name):
    return json.loads((ROOT / "tests/aws_samples" / name).read_text().replace("{{{", "").replace("}}}", ""))


def shape(v):
    """Keys and types. A map with free keys is compared by the type of its values."""
    if isinstance(v, dict):
        return {k: {str(shape(y)) for y in x.values()} if k in FREE and x else shape(x) for k, x in v.items()}
    return [shape(x) for x in v[:1]] if isinstance(v, list) else type(v).__name__


# -- the shape of each event ------------------------------------------------------------------------------------------
STREAM = {"key": "Id", "clock": Clock(datetime(2015, 4, 9, tzinfo=timezone.utc))}
NEW, CHANGED = {"Id": 101, "Message": "New item!"}, {"Id": 101, "Message": "This item has changed"}


def test_dynamodb_stream_records_equal_the_aws_sample():
    changes = (Change(new=NEW), Change(old=NEW, new=CHANGED), Change(old=CHANGED))
    event = sources.dynamodb_stream("orders", *changes, **STREAM)
    expected = sample("DynamoDBUpdate.json")
    assert [shape(r) for r in event["Records"]] == [shape(r) for r in expected["Records"]]
    for got, want in zip(event["Records"], expected["Records"], strict=True):
        for field in ("Keys", "NewImage", "OldImage", "SizeBytes", "StreamViewType"):
            assert got["dynamodb"].get(field) == want["dynamodb"].get(field), (want["eventName"], field)
        assert (got["eventName"], got["eventVersion"]) == (want["eventName"], want["eventVersion"])
    numbers = [int(r["dynamodb"]["SequenceNumber"]) for r in event["Records"]]
    assert numbers == sorted(set(numbers))


@pytest.mark.parametrize(
    "view, images",
    [
        ("NEW_AND_OLD_IMAGES", {"NewImage", "OldImage"}),
        ("NEW_IMAGE", {"NewImage"}),
        ("OLD_IMAGE", {"OldImage"}),
        ("KEYS_ONLY", set()),
    ],
)
def test_the_stream_view_type_decides_which_images_a_record_has(view, images):
    (record,) = sources.dynamodb_stream("t", Change(NEW, CHANGED), view=view, **STREAM)["Records"]
    assert {k for k in record["dynamodb"] if k.endswith("Image")} == images


def test_every_dynamodb_type_can_be_sent_as_json():
    item = {
        "pk": "a",
        "f": 1.5,
        "d": Decimal("2"),
        "b": b"xy",
        "s": {"b", "a"},
        "bs": {b"q"},
        "l": [None, {"SS": True}],
    }
    (record,) = json.loads(json.dumps(sources.dynamodb_stream("t", Change(new=item))))["Records"]
    assert record["dynamodb"]["NewImage"] == {
        "pk": {"S": "a"},
        "f": {"N": "1.5"},
        "d": {"N": "2"},
        "b": {"B": "eHk="},
        "s": {"SS": ["a", "b"]},
        "bs": {"BS": ["cQ=="]},
        "l": {"L": [{"NULL": True}, {"M": {"SS": {"BOOL": True}}}]},
    }
    # pk 2+1, f 1+2, d 1+2, b 1+2, s 1+2, bs 2+1, l 1+3+(1+1)+(1+3+2+1+1); and the key pk once more, 2+1
    assert record["dynamodb"]["SizeBytes"] == 18 + 14 + 3


@pytest.mark.parametrize(
    "call, why",
    [
        (lambda: sources.dynamodb_stream("t", Change(NEW, NEW), key="Id"), "no stream record when nothing changes"),
        (lambda: sources.dynamodb_stream("t", Change(new=NEW)), "no key attribute 'pk'"),
        (lambda: sources.dynamodb_stream("t", Change(new=NEW), key="Id", view="ALL"), "view is one of"),
    ],
)
def test_a_change_dynamodb_would_not_write_is_refused(call, why):
    with pytest.raises(MockError, match=why):
        call()


def test_kinesis_records_have_the_fields_and_types_of_the_aws_sample():
    event = sources.kinesis("clicks", b"Hello", {"n": 1}, partition_key="k", shard=6)
    expected = shape(sample("Kinesis.json"))
    assert shape(event) == expected
    first, second = event["Records"]
    assert first["eventID"] == f"shardId-000000000006:{first['kinesis']['sequenceNumber']}"
    assert first["eventSourceARN"] == "arn:aws:kinesis:us-west-2:123456789012:stream/clicks"
    assert [base64.b64decode(r["kinesis"]["data"]) for r in (first, second)] == [b"Hello", b'{"n": 1}']


CLIENT_CERT = "clientCert"  # only with mutual TLS


def test_rest_api_requests_have_the_fields_and_types_of_the_aws_samples():
    event = sources.rest_api(
        "POST",
        "/my/path?foo=bar",
        body=b"eyJ0ZXN0IjoiYm9keSJ9",
        resource="/{proxy+}",
        stage_variables={"baz": "qux"},
        authorizer={"claims": None, "scopes": None},
    )
    sam, docs = sample("AwsProxy.json"), sample("docs-RestApi.json")
    sam["queryStringParameters"] = {"foo": "bar"}  # a placeholder word in the sample
    assert set(event) == set(sam) == set(docs)
    got = shape(event)
    context = got.pop("requestContext")
    want = shape(sam)
    sam_context = want.pop("requestContext")
    assert got == want
    docs_context = shape(docs)["requestContext"]
    docs_context["identity"].pop(CLIENT_CERT)
    docs_context["resourceId"] = "str"  # null in the documentation, an id in the SAM sample
    assert context == docs_context
    assert sam_context["identity"].items() <= context.pop("identity").items()
    sam_context.pop("identity")
    assert sam_context.items() <= context.items()


def test_rest_api_repeats_the_example_request_of_the_documentation():
    docs = sample("docs-RestApi.json")
    event = sources.rest_api(
        "get",
        "/my/path?parameter1=value1&parameter2=value1&parameter2=value2&parameter3=value1,value2",
        headers={"header1": "value1", "header2": ["value1", "value2"], "header3": "value1,value2"},
    )
    for field in ("httpMethod", "path", "resource", "queryStringParameters", "multiValueQueryStringParameters"):
        assert event[field] == docs[field], field
    for field in ("headers", "multiValueHeaders"):
        assert {k: v for k, v in event[field].items() if k.startswith("header")} == docs[field]
    assert (event["pathParameters"], event["body"], event["isBase64Encoded"]) == (None, None, False)
    assert sources.rest_api("GET")["queryStringParameters"] is None


def test_http_api_requests_have_the_fields_and_types_of_the_aws_sample():
    want = sample("HttpApi.json")
    want["requestContext"].pop("authentication")  # only with mutual TLS
    event = sources.http_api(
        "POST",
        "/my/path?parameter1=value1&parameter1=value2&parameter2=value",
        body="Hello",
        headers={"Header1": "value1", "Header2": ["value1", "value2"], "Cookie": "cookie1; cookie2"},
        route="POST /my/{name}",
        stage_variables={"stageVariable1": "value1"},
        authorizer={"jwt": {"claims": {"claim1": "value1"}, "scopes": ["scope1"]}},
    )
    assert shape(event) == shape(want)
    for field in ("rawQueryString", "cookies", "queryStringParameters"):
        assert event[field] == want[field], field
    assert (event["headers"]["header1"], event["headers"]["header2"]) == ("value1", "value1,value2")
    assert event["routeKey"] == event["requestContext"]["routeKey"] == "POST /my/{name}"
    assert event["pathParameters"] == {"name": "path"}


def test_a_function_url_request_has_the_fields_and_types_of_the_aws_sample():
    want = sample("docs-FunctionUrl.json")
    event = sources.function_url(
        "POST",
        "/my/path?parameter1=value1&parameter1=value2&parameter2=value",
        body="Hello from client!",
        headers={"cookie": "cookie1; cookie2"},
        iam=want["requestContext"]["authorizer"]["iam"],
    )
    assert shape(event) == shape(want)


def test_a_request_without_query_cookies_or_body_lacks_those_fields_in_payload_2():
    want = set(sample("powertools-FunctionUrlGet.json"))
    assert {"cookies", "queryStringParameters", "body"}.isdisjoint(want)
    assert set(sources.http_api("GET")) == want
    assert set(sources.function_url("GET")) - {"pathParameters", "stageVariables"} == want


def test_load_balancer_requests_have_the_fields_and_types_of_the_aws_samples():
    one = sources.alb("GET", "/lambda?query=1234ABCD", body="hi", headers={"content-type": "text/plain"})
    assert shape(one) == shape(sample("ALBRequest.json"))
    several = sources.alb("GET", "/todos?parameter1=value1&parameter1=value2&parameter2=value", multi_value=True)
    want = sample("powertools-AlbMultiValue.json")
    assert shape(several) == shape(want)
    assert several["multiValueQueryStringParameters"] == want["multiValueQueryStringParameters"]
    assert (several["body"], several["isBase64Encoded"]) == (want["body"], want["isBase64Encoded"])


def test_a_load_balancer_keeps_the_last_value_and_does_not_decode_the_query():
    event = sources.alb("GET", "/?myKey=val1&myKey=a%20b", headers={"Cookie": ["name1=value1", "name2=value2"]})
    assert event["queryStringParameters"] == {"myKey": "a%20b"}
    assert event["headers"]["cookie"] == "name2=value2"


@pytest.mark.parametrize(
    "headers, encoded",
    [
        ({"Content-Type": "application/json; charset=utf-8"}, False),
        ({"Content-Type": "text/csv"}, False),
        ({"Content-Type": "application/x-www-form-urlencoded"}, True),
        ({}, True),
        ({"Content-Type": "text/csv", "Content-Encoding": "gzip"}, True),
    ],
)
def test_a_load_balancer_sends_other_bodies_than_text_in_base64(headers, encoded):
    event = sources.alb("POST", "/", body="a=1", headers=headers)
    assert (event["body"], event["isBase64Encoded"]) == ("YT0x" if encoded else "a=1", encoded)


def test_a_scheduled_rule_has_the_fields_and_types_of_the_aws_sample():
    event = sources.scheduled_rule("nightly")
    assert event.pop("version") == "0"  # every EventBridge event has it; the SAM sample leaves it out
    assert shape(event) == shape(sample("ScheduledEvent.json"))
    assert event["resources"] == ["arn:aws:events:us-west-2:123456789012:rule/nightly"]


def test_scheduler_without_input_sends_an_event_whose_detail_is_text():
    event, want = sources.scheduler("aaaaa", region="us-east-1"), sample("powertools-Scheduler.json")
    assert shape(event) == shape(want)
    for field in ("source", "detail-type", "resources", "detail"):
        assert event[field] == want[field], field


def test_scheduler_sends_its_input_with_the_context_words_filled_in():
    clock = Clock(datetime(2022, 3, 22, 18, 59, 43, tzinfo=timezone.utc))
    got = sources.scheduler("s", input={"at": "<aws.scheduler.scheduled-time>", "n": 1}, clock=clock)
    assert got == {"at": "2022-03-22T18:59:43Z", "n": 1}
    assert sources.scheduler("s", input={}) == {}


def s3_shape(**object_fields):
    """The documented record of version 2.7 with other fields in `object`."""
    want = shape(sample("docs-S3Put.json"))
    obj = want["Records"][0]["s3"]["object"]
    for k, kind in object_fields.items():
        obj.pop(k, None)
        if kind:
            obj[k] = kind
    return want


@pytest.mark.parametrize("name", ["ObjectCreated:Put", "ObjectCreated:Post", "s3:ObjectCreated:Put"])
def test_s3_created_events_have_the_fields_and_types_of_the_aws_sample(name):
    event = sources.s3(name, "b", "in/red flower.jpg", size=3, etag='"abc"', version_id="v1")
    assert shape(event) == s3_shape()
    (record,) = event["Records"]
    assert (record["eventName"], record["eventVersion"]) == (name.removeprefix("s3:"), "2.7")
    obj = record["s3"]["object"]
    assert (obj["key"], obj["size"], obj["eTag"], obj["versionId"]) == ("in/red+flower.jpg", 3, "abc", "v1")


def test_s3_copy_says_whether_the_object_has_annotations():
    assert shape(sources.s3("ObjectCreated:Copy", "b", "k", version_id="v")) == s3_shape(hasObjectAnnotation="bool")


def test_s3_multipart_upload_carries_the_upload_id():
    event = sources.s3("ObjectCreated:CompleteMultipartUpload", "b", "k", version_id="v", upload_id="u-1")
    assert event["Records"][0].pop("multipartUploadEventData") == {"uploadId": "u-1"}
    assert shape(event) == s3_shape()


def test_s3_delete_has_the_fields_and_types_of_the_aws_sample():
    event = sources.s3("ObjectRemoved:Delete", "b", "k", size=5)
    assert shape(event) == shape(sample("S3Delete.json"))
    assert "size" not in event["Records"][0]["s3"]["object"]


def test_s3_delete_marker_has_the_version_id_of_the_marker():
    event = sources.s3("ObjectRemoved:DeleteMarkerCreated", "b", "k", version_id="m-1")
    assert shape(event) == s3_shape(size=None, eTag=None)
    with pytest.raises(MockError, match="exists only in a bucket with versioning"):
        sources.s3("ObjectRemoved:DeleteMarkerCreated", "b", "k")


def test_an_unknown_s3_event_names_the_known_ones():
    with pytest.raises(MockError, match="ObjectCreated:Rename.*use one of ObjectCreated:Put, "):
        sources.s3("ObjectCreated:Rename", "b", "k")


def test_s3_events_of_one_clock_have_rising_sequencers():
    clock = Clock()
    a, b = (sources.s3("ObjectCreated:Put", "b", "k", clock=clock)["Records"][0]["s3"]["object"] for _ in "ab")
    assert a["sequencer"] < b["sequencer"]


def test_the_s3_test_event_equals_the_documented_one_and_has_no_records():
    event = sources.s3_test_event("b")
    assert shape(event) == shape(sample("docs-S3TestEvent.json"))
    assert (event["Event"], "Records" in event) == ("s3:TestEvent", False)


# -- building a request ------------------------------------------------------------------------------------------------
def test_json_is_sent_as_text_with_its_content_type():
    event = sources.http_api("POST", "/orders", json={"a": 1}, query={"q": ["x y", "z"]})
    assert (event["body"], event["headers"]["content-type"]) == ('{"a": 1}', "application/json")
    assert (event["rawQueryString"], event["queryStringParameters"]) == ("q=x+y&q=z", {"q": "x y,z"})
    typed = sources.http_api("POST", json={}, headers={"content-type": "application/merge-patch+json"})
    assert typed["headers"]["content-type"] == "application/merge-patch+json"


@pytest.mark.parametrize(
    "build, why",
    [
        (lambda: sources.http_api("GET", "orders"), "a request path starts with '/'"),
        (lambda: sources.rest_api("POST", "/", json={}, body="x"), "json= or body=, not both"),
        (lambda: sources.http_api("GET", "/a", route="POST /a"), "'POST /a' does not take GET"),
        (lambda: sources.http_api("GET", "/a/b", route="GET /a/{x}/c"), "'/a/b' does not match the route"),
        (lambda: sources.rest_api("GET", "/a/b/c", resource="/a/{x}"), "'/a/b/c' does not match the route"),
    ],
)
def test_a_request_that_cannot_exist_is_refused(build, why):
    with pytest.raises(MockError, match=why):
        build()


# -- invoke ----------------------------------------------------------------------------------------------------------
OK = {"statusCode": 201, "headers": {"Content-Type": "application/json"}, "body": '{"id": "o-1"}'}
FULL = {**OK, "isBase64Encoded": False}
REQUESTS = {
    "rest_api": sources.rest_api("GET"),
    "http_api": sources.http_api("GET"),
    "function_url": sources.function_url("GET"),
    "alb": sources.alb("GET"),
}


def answer(event, value):
    return Kit().invoke(lambda e, c: value, event)


@pytest.mark.parametrize("kind", REQUESTS)
def test_an_answer_in_the_documented_format_becomes_a_response(kind):
    r = answer(REQUESTS[kind], FULL)
    assert (r.status, r.headers["content-type"], r.json()) == (201, "application/json", {"id": "o-1"})
    assert repr(r) == """Response(201, '{"id": "o-1"}')"""


BAD = [
    ({**FULL, "body": {"id": 1}}, "body is dict, not text"),
    ({**FULL, "headers": {"Content-Length": 12}}, "header 'Content-Length' is int, not text"),
    ({**FULL, "headers": ["a"]}, "headers is list"),
    ({**FULL, "statusCode": 99}, "statusCode is 99"),
    ({**FULL, "statusCode": 201.5}, r"statusCode is 201\.5"),
    ({**FULL, "statusCode": "abc"}, "statusCode is 'abc'"),
    ({**FULL, "statusCode": True}, "statusCode is True"),
    ({**FULL, "isBase64Encoded": "false"}, "isBase64Encoded is 'false'"),
    ({**FULL, "isBase64Encoded": True}, "isBase64Encoded is true and the body is not Base64"),
]


@pytest.mark.parametrize("kind", REQUESTS)
@pytest.mark.parametrize("value, why", BAD, ids=[w for _, w in BAD])
def test_an_answer_in_another_format_fails_and_says_what_the_client_gets(kind, value, why):
    with pytest.raises(MockError, match=f"cannot use the handler's answer: {why}.*On AWS the client gets .*https://"):
        answer(REQUESTS[kind], value)


@pytest.mark.parametrize(
    "kind, value, why",
    [
        ("rest_api", {"body": "x"}, "statusCode is missing.*502 Bad Gateway"),
        ("rest_api", "hello", "it is str, not an object with a statusCode.*502"),
        ("rest_api", {**OK, "statusCode": "200"}, "statusCode is '200'"),
        ("rest_api", {**OK, "multiValueHeaders": {"a": "b"}}, "multiValueHeaders is not an object of lists"),
        ("alb", OK, "isBase64Encoded is missing.*502 Bad Gateway"),
        ("alb", {"statusCode": 200, "isBase64Encoded": False}, "headers is missing"),
        ("http_api", {**OK, "cookies": "a=1"}, "cookies is not a list of text.*500"),
    ],
)
def test_the_parts_each_front_door_needs(kind, value, why):
    with pytest.raises(MockError, match=why):
        answer(REQUESTS[kind], value)


def test_a_load_balancer_with_multi_value_headers_wants_them_in_the_answer():
    event = sources.alb("GET", multi_value=True)
    with pytest.raises(MockError, match="multiValueHeaders is missing"):
        answer(event, FULL)
    r = answer(event, {"statusCode": 200, "isBase64Encoded": False, "multiValueHeaders": {"Set-Cookie": ["a", "b"]}})
    assert (r.headers.getlist("set-cookie"), r.text) == (["a", "b"], "")


def test_payload_2_makes_a_200_of_an_answer_without_a_status_code():
    r = answer(REQUESTS["http_api"], {"message": "Hello from Lambda!"})
    assert (r.status, r.headers["Content-Type"], r.json()) == (
        200,
        "application/json",
        {"message": "Hello from Lambda!"},
    )
    assert answer(REQUESTS["http_api"], "Hello from Lambda!").text == "Hello from Lambda!"
    assert answer(REQUESTS["function_url"], "Hello, world!").text == '"Hello, world!"'  # the page shows the quotes
    assert answer(REQUESTS["http_api"], None).text == "null"


def test_payload_2_takes_the_status_code_as_text_and_sends_cookies_as_headers():
    r = answer(REQUESTS["http_api"], {**OK, "statusCode": "201", "cookies": ["a=1", "b=2; Max-Age=5"]})
    assert (r.status, r.headers.getlist("Set-Cookie")) == (201, ["a=1", "b=2; Max-Age=5"])


def test_rest_api_merges_single_and_multi_value_headers():
    value = {"statusCode": 200, "headers": {"X": "1", "Y": "2"}, "multiValueHeaders": {"X": ["1", "3"]}}
    r = answer(REQUESTS["rest_api"], value)
    assert (r.headers.getlist("x"), r.headers.getlist("y")) == (["1", "3"], ["2"])


def test_a_base64_body_arrives_as_bytes():
    r = answer(REQUESTS["rest_api"], {"statusCode": 200, "isBase64Encoded": True, "body": "/wA="})
    assert r.body == b"\xff\x00"


def test_a_value_lambda_cannot_write_as_json_fails():
    assert answer(REQUESTS["http_api"], {"n": Decimal("2"), "f": Decimal("2.5")}).json() == {"n": 2, "f": 2.5}
    with pytest.raises(MockError, match="Lambda cannot turn the handler's answer into JSON: .*datetime"):
        answer(REQUESTS["http_api"], {"at": datetime.now(timezone.utc)})


def test_the_handler_gets_a_copy_of_the_event_a_context_and_the_function_environment():
    event = sources.kinesis("s", b"x", region="eu-west-1")

    def worker(e, context):
        e.pop("Records", None)
        return context.function_name, os.environ["AWS_LAMBDA_FUNCTION_NAME"], os.environ["AWS_REGION"]

    assert Kit().invoke(worker, event) == ("worker", "worker", "eu-west-1")
    assert len(event["Records"]) == 1
    assert Kit().invoke(worker, event, function_name="clicks-prod")[0] == "clicks-prod"
    assert Kit().invoke(worker, sources.scheduled_rule("n", region="ca-central-1"))[2] == "ca-central-1"
    assert Kit().invoke(worker, {"region": "north"})[2] == "us-west-2"  # the caller's own word, not a Region


def test_an_error_a_timeout_and_a_coroutine_are_not_an_answer():
    def broken(e, c):
        raise KeyError("sku")

    async def late(e, c):
        return OK

    kit = Kit()
    with pytest.raises(KeyError, match="sku"):
        kit.invoke(broken, REQUESTS["http_api"])
    with pytest.raises(MockError, match="returned a coroutine"):
        kit.invoke(late, REQUESTS["http_api"])
    with pytest.raises(TimeoutError, match=r"timed out after 3\.00 seconds"):
        kit.invoke(lambda e, c: kit.clock.advance(seconds=4), REQUESTS["http_api"])


def test_response_needs_the_event_of_a_request():
    with pytest.raises(MockError, match="needs the event of an HTTP request"):
        sources.response(sources.kinesis("s", b"x"), OK)
