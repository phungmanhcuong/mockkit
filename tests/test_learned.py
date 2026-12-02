"""Features adopted from similar projects (LOG-229). Each test was written first and failed on the code before."""

import time

import requests

from mockkit import HttpMock


# A. The marker alone activates the mocks (measured: marker without the fixture sent calls to real AWS)
def test_marker_without_fixture_still_mocks(pytester, monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")  # if not mocked: connection refused, never AWS
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    pytester.makefile(
        ".json", s='{"aws": [{"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["tbl"]}}]}'
    )
    pytester.makepyfile("""
        import boto3, pytest

        @pytest.mark.mockkit("s.json")
        def test_no_fixture_argument():
            c = boto3.client("dynamodb", region_name="ap-southeast-1")
            assert c.list_tables()["TableNames"] == ["tbl"]
    """)
    pytester.runpytest("-p", "no:cacheprovider").assert_outcomes(passed=1)


# B. Starting and stopping the HTTP server is fast (measured: stop() took 0.502 s)
def test_http_server_start_and_stop_are_fast():
    m = HttpMock([{"method": "GET", "path": "/x", "json": {}}])
    t = time.perf_counter()
    m.start()
    requests.get(m.url + "/x", timeout=5)
    m.stop()
    assert time.perf_counter() - t < 0.15


# C. Stubbed errors go through botocore's own retry decision (real botocore retries a throttle; mockkit raised it)
import boto3  # noqa: E402
import pytest  # noqa: E402
from botocore.config import Config  # noqa: E402

from mockkit import AwsMock  # noqa: E402

THROTTLE_THEN_OK = [
    {
        "service": "dynamodb",
        "operation": "ListTables",
        "times": 1,
        "error": {"code": "ThrottlingException", "message": "Rate exceeded", "status": 400},
    },
    {"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["tbl"]}},
]


@pytest.mark.parametrize("mode", ["standard", "legacy", "adaptive"])
def test_throttle_is_retried_like_real_botocore(mode):
    c = boto3.client("dynamodb", region_name="ap-southeast-1", config=Config(retries={"mode": mode, "max_attempts": 3}))
    with AwsMock(THROTTLE_THEN_OK) as m:
        assert c.list_tables()["TableNames"] == ["tbl"]
    assert len(m.calls) == 2


CONFIGS = [
    Config(),
    Config(retries={"max_attempts": 1}),
    Config(retries={"mode": "legacy", "max_attempts": 1}),
    Config(retries={"mode": "standard", "max_attempts": 1}),
    Config(retries={"mode": "standard", "max_attempts": 3}),
    Config(retries={"mode": "adaptive", "max_attempts": 2}),
    Config(retries={"total_max_attempts": 1}),
]
THROTTLE_WIRE = {"__type": "com.amazonaws.dynamodb.v20120810#ThrottlingException", "message": "Rate exceeded"}


def _outcome(call):
    try:
        return call()["TableNames"]
    except Exception as e:  # noqa: BLE001 - the exception type is the outcome
        return type(e).__name__


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: str(c.retries))
@pytest.mark.parametrize("errors", [1, 50], ids=["throttle-once", "always-throttled"])
def test_retries_match_real_botocore_over_http(config, errors, monkeypatch):
    """Same client config, same error sequence: real botocore over HTTP (a local server speaking DynamoDB's wire
    format) and mockkit must end with the same result after the same number of attempts."""
    monkeypatch.delenv("AWS_RETRY_MODE", raising=False)
    monkeypatch.delenv("AWS_MAX_ATTEMPTS", raising=False)
    monkeypatch.setattr("botocore.endpoint.time.sleep", lambda s: None)  # backoff length does not change the outcome
    wire = HttpMock(
        [
            {"method": "POST", "path": "/", "times": errors, "status": 400, "json": THROTTLE_WIRE},
            {"method": "POST", "path": "/", "json": {"TableNames": ["tbl"]}},
        ]
    ).start()
    real_client = boto3.client("dynamodb", region_name="ap-southeast-1", endpoint_url=wire.url, config=config)
    real = (_outcome(real_client.list_tables), len(wire.calls))
    wire.stop()
    stubs = [{**THROTTLE_THEN_OK[0], "times": errors}, THROTTLE_THEN_OK[1]]
    client = boto3.client("dynamodb", region_name="ap-southeast-1", config=config)
    with AwsMock(stubs) as m:
        mocked = (_outcome(client.list_tables), len(m.calls))
    assert mocked == real


def test_non_retryable_error_is_raised_at_once():
    stub = {
        "service": "dynamodb",
        "operation": "PutItem",
        "error": {"code": "ConditionalCheckFailedException", "message": "The conditional request failed"},
    }
    c = boto3.client("dynamodb", region_name="ap-southeast-1")
    with AwsMock([stub]) as m, pytest.raises(c.exceptions.ConditionalCheckFailedException):
        c.put_item(TableName="tbl", Item={"pk": {"S": "a"}})
    assert len(m.calls) == 1


def test_retries_do_not_sleep():
    c = boto3.client(
        "dynamodb", region_name="ap-southeast-1", config=Config(retries={"mode": "standard", "max_attempts": 5})
    )
    stubs = [{**THROTTLE_THEN_OK[0], "times": 4}, THROTTLE_THEN_OK[1]]
    t = time.perf_counter()
    with AwsMock(stubs):
        c.list_tables()
    assert time.perf_counter() - t < 0.5  # real backoff for 4 retries would take seconds


# Q. Async clients (aiobotocore / aioboto3): before-call is emitted the same way, the patch point differs
def test_async_client_gets_the_stub():
    import asyncio

    from aiobotocore.session import get_session

    async def main():
        async with get_session().create_client(
            "dynamodb", region_name="ap-southeast-1", endpoint_url="http://127.0.0.1:9"
        ) as c:  # unmocked: refused, not AWS
            return (await c.list_tables())["TableNames"]

    with AwsMock([{"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["tbl"]}}]) as m:
        assert asyncio.run(main()) == ["tbl"]
    assert len(m.calls) == 1


def test_async_client_error_is_raised_as_modeled_exception():
    import asyncio

    from aiobotocore.session import get_session

    stub = {
        "service": "dynamodb",
        "operation": "PutItem",
        "error": {"code": "ConditionalCheckFailedException", "message": "The conditional request failed"},
    }

    async def main():
        async with get_session().create_client(
            "dynamodb", region_name="ap-southeast-1", endpoint_url="http://127.0.0.1:9"
        ) as c:
            try:
                await c.put_item(TableName="tbl", Item={"pk": {"S": "a"}})
            except c.exceptions.ConditionalCheckFailedException:
                return "conflict"

    with AwsMock([stub]):
        assert asyncio.run(main()) == "conflict"


# J. Requests are checked against the OpenAPI contract too (Prism validates requests; mockkit checked responses only)
QUOTES_SPEC = """
openapi: 3.0.3
info: {title: carrier, version: "1"}
paths:
  /v1/quotes:
    post:
      parameters:
        - {name: currency, in: query, required: true, schema: {type: string, enum: [SGD, USD]}}
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [sku, qty]
              additionalProperties: false
              properties:
                sku: {type: string}
                qty: {type: integer, minimum: 1}
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema: {type: object, required: [price_cents], properties: {price_cents: {type: integer}}}
"""


def _contract_kit(write):
    from mockkit import Kit

    write("carrier.yaml", QUOTES_SPEC)
    return Kit(
        write(
            "m.json",
            {
                "openapi": "carrier.yaml",
                "http": [{"method": "POST", "path": "/v1/quotes", "json": {"price_cents": 1500}}],
            },
        )
    )


@pytest.mark.parametrize(
    "query, body, needle",
    [
        ("?currency=SGD", {"sku": "kettle", "qty": "2"}, "body at qty: '2' is not of type 'integer'"),
        ("?currency=SGD", {"sku": "kettle"}, "body at (root): 'qty' is a required property"),
        ("?currency=SGD", {"sku": "kettle", "qty": 1, "colour": "red"}, "Additional properties are not allowed"),
        ("", {"sku": "kettle", "qty": 1}, "query parameter 'currency' is required"),
        ("?currency=GBP", {"sku": "kettle", "qty": 1}, "query currency: 'GBP' is not one of"),
    ],
)
def test_requests_that_break_the_contract_fail_the_test(write, query, body, needle):
    from mockkit import MockError

    kit = _contract_kit(write)
    with pytest.raises(MockError) as e, kit:
        r = requests.post(f"{kit.url}/v1/quotes{query}", json=body, timeout=5)
        assert r.status_code == 200  # the stub still answers; the violation is reported at teardown
    assert needle in str(e.value)


def test_a_valid_request_passes(write):
    kit = _contract_kit(write)
    with kit:
        assert requests.post(f"{kit.url}/v1/quotes?currency=SGD", json={"sku": "kettle", "qty": 2}, timeout=5).ok


# D. Connection-level faults (WireMock: CONNECTION_RESET_BY_PEER, EMPTY_RESPONSE); mockkit had status and delay only
@pytest.mark.parametrize("fault", ["connection_reset", "empty_response"])
def test_fault_reaches_the_client_as_a_connection_error(fault):
    m = HttpMock(
        [
            {"method": "GET", "path": "/x", "times": 1, "fault": fault},
            {"method": "GET", "path": "/x", "json": {"ok": True}},
        ]
    )
    with m:
        with pytest.raises(requests.exceptions.ConnectionError):
            requests.get(m.url + "/x", timeout=5)
        assert requests.get(m.url + "/x", timeout=5).json() == {"ok": True}  # the server keeps serving
        m.raise_handler_errors()


def test_unknown_fault_is_rejected():
    from mockkit import MockError

    with pytest.raises(MockError, match="fault"):
        HttpMock([{"method": "GET", "path": "/x", "fault": "explode"}])


# F. Exact JSON body match (responses: json_params_matcher strict_match=True); mockkit matched subsets only
def test_json_exact_rejects_extra_fields():
    m = HttpMock([{"method": "POST", "path": "/x", "match": {"json_exact": {"a": 1}}, "json": {"ok": True}}])
    with m:
        assert requests.post(m.url + "/x", json={"a": 1}, timeout=5).status_code == 200
        assert requests.post(m.url + "/x", json={"a": 1, "x": 2}, timeout=5).status_code == 501
        assert requests.post(m.url + "/x", json={"a": True}, timeout=5).status_code == 501  # true is not 1


# H. Response templating from the request, opt-in (WireMock response-template); one stub per id before
def test_template_echoes_path_query_and_body_values():
    m = HttpMock(
        [
            {
                "method": "POST",
                "path": "/users/{user-id}/orders",
                "template": True,
                "status": 201,
                "json": {
                    "user": "{{path.user-id}}",
                    "lang": "{{query.lang}}",
                    "qty": "{{json.order.qty}}",
                    "note": "order for {{path.user-id}}",
                    "literal": "{{not a placeholder",
                },
            }
        ]
    )
    with m:
        r = requests.post(m.url + "/users/u-7/orders?lang=vi", json={"order": {"qty": 3}}, timeout=5)
    assert r.json() == {
        "user": "u-7",
        "lang": "vi",
        "qty": 3,
        "note": "order for u-7",
        "literal": "{{not a placeholder",
    }


def test_without_template_braces_stay_literal():
    m = HttpMock([{"method": "GET", "path": "/users/{id}", "json": {"id": "{{path.id}}"}}])
    with m:
        assert requests.get(m.url + "/users/7", timeout=5).json() == {"id": "{{path.id}}"}
