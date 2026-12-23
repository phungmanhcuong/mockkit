"""Events that do not start with a message the code sent (design F): HTTP requests, streams, schedules and the other
S3 events, each built as AWS hands it to a Lambda function. tests/test_sources.py compares every builder key by key
and type by type with a sample AWS publishes.

    r = mockkit.invoke(shop.api, sources.http_api("POST", "/orders", json={"sku": "kettle"}))
    assert (r.status, r.json()["sku"]) == (201, "kettle")

A builder returns a plain dict: change what your test needs. The last part connects a story to the
delivery of stream records, whose rules are in flow.py."""

from __future__ import annotations

import base64
import hashlib
import inspect
import itertools
import json as jsonlib
import re
import sys
import threading
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, quote_plus, urlencode

from werkzeug.datastructures import Headers

from .clock import Clock
from .events import ACCOUNT, SEQUENCER_BASE, Message, _b64, to_queue
from .flow import (
    DEFAULT_TIMEOUT,
    MAX_TIMEOUT,
    Consumer,
    Dropped,
    LambdaContext,
    StreamConsumer,
    default_region,
    event_region,
    lambda_env,
    sequence_number,
)
from .spec import MockError

if TYPE_CHECKING:
    from . import Kit
    from .story import Result, Story

Values = Mapping[str, "str | Sequence[str]"]
"""Header or query values by name; a list is the same name sent several times."""

SOURCE_IP = "203.0.113.10"  # an address reserved for documentation
_REQUESTS = itertools.count(1)


def _region(region: str | None) -> str:
    return region or default_region()


# -- HTTP requests ---------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Request:
    path: str
    raw_query: str
    headers: list[tuple[str, str]]
    body: str | bytes | None

    def header(self, name: str) -> str:
        return next((v for k, v in reversed(self.headers) if k.lower() == name), "")

    def lowered(self) -> list[tuple[str, str]]:
        return [(k.lower(), v) for k, v in self.headers]

    def query(self) -> list[tuple[str, str]]:
        return parse_qsl(self.raw_query, keep_blank_values=True)


def _pairs(values: Values | None) -> list[tuple[str, str]]:
    return [(k, v) for k, vs in (values or {}).items() for v in ([vs] if isinstance(vs, str) else vs)]


def _request(
    target: str, json: Any, body: str | bytes | None, headers: Values | None, query: Values | None, host: str
) -> _Request:
    path, _, raw = target.partition("?")
    if not path.startswith("/"):
        raise MockError(f"a request path starts with '/', not {target!r}")
    if json is not None and body is not None:
        raise MockError("give a request json= or body=, not both")
    sent = _pairs(headers)
    names = {k.lower() for k, _ in sent}
    usual = {
        "Host": host,
        "User-Agent": "mockkit",
        "X-Amzn-Trace-Id": "Root=1-00000000-000000000000000000000000",
        "X-Forwarded-For": SOURCE_IP,
        "X-Forwarded-Port": "443",
        "X-Forwarded-Proto": "https",
    }
    if json is not None:
        body = jsonlib.dumps(json)
        usual["Content-Type"] = "application/json"
    sent = [(k, v) for k, v in usual.items() if k.lower() not in names] + sent
    more = urlencode(_pairs(query))
    return _Request(path, "&".join(q for q in (raw, more) if q), sent, body)


def _lists(pairs: list[tuple[str, str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in pairs:
        out.setdefault(k, []).append(v)
    return out


def _commas(pairs: list[tuple[str, str]]) -> dict[str, str]:
    return {k: ",".join(vs) for k, vs in _lists(pairs).items()}


def _path_parameters(template: str, path: str) -> dict[str, str] | None:
    """The `{id}` and `{proxy+}` parts of a route, read from the path as API Gateway does."""
    names = re.findall(r"\{(\w+)\+?\}", template)
    parts = re.split(r"(\{\w+\+?\})", template)
    rx = "".join(
        re.escape(p) if not p.startswith("{") else f"(?P<{p.strip('{+}')}>{'.+' if p.endswith('+}') else '[^/]+'})"
        for p in parts
    )
    found = re.fullmatch(rx, path)
    if found is None:
        raise MockError(f"the path {path!r} does not match the route {template!r}")
    return found.groupdict() if names else None


def _when(clock: Clock) -> str:
    return clock.now().astimezone(timezone.utc).strftime("%d/%b/%Y:%H:%M:%S +0000")


def rest_api(
    method: str,
    target: str = "/",
    *,
    json: Any = None,
    body: str | bytes | None = None,
    headers: Values | None = None,
    query: Values | None = None,
    resource: str | None = None,
    stage: str = "prod",
    stage_variables: dict[str, str] | None = None,
    authorizer: dict | None = None,
    region: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """An API Gateway REST API request (Lambda proxy integration, payload 1.0). `target` is the path, with its query
    if you like; `resource="/orders/{id}"` fills `pathParameters`.
    https://docs.aws.amazon.com/apigateway/latest/developerguide/set-up-lambda-proxy-integrations.html"""
    clock = clock or Clock()
    host = f"mockkit.execute-api.{_region(region)}.amazonaws.com"
    r = _request(target, json, body, headers, query, host)
    several, asked = _lists(r.headers), _lists(r.query())
    nobody = dict.fromkeys(
        (
            "cognitoIdentityPoolId",
            "accountId",
            "cognitoIdentityId",
            "caller",
            "accessKey",
            "cognitoAuthenticationType",
            "cognitoAuthenticationProvider",
            "principalOrgId",
            "userArn",
            "user",
        )
    )
    context: dict[str, Any] = {
        "accountId": ACCOUNT,
        "apiId": "mockkit",
        "domainName": host,
        "domainPrefix": "mockkit",
        "extendedRequestId": "mockkit",
        "httpMethod": method.upper(),
        "identity": {**nobody, "sourceIp": SOURCE_IP, "userAgent": r.header("user-agent")},
        "path": f"/{stage}{r.path}",
        "protocol": "HTTP/1.1",
        "requestId": "mockkit",
        "requestTime": _when(clock),
        "requestTimeEpoch": clock.millis(),
        "resourceId": "mockkit",
        "resourcePath": resource or r.path,
        "stage": stage,
    }
    if authorizer is not None:
        context["authorizer"] = authorizer
    return {
        "resource": resource or r.path,
        "path": r.path,
        "httpMethod": method.upper(),
        "headers": {k: vs[-1] for k, vs in several.items()},
        "multiValueHeaders": several,
        "queryStringParameters": {k: vs[-1] for k, vs in asked.items()} or None,
        "multiValueQueryStringParameters": asked or None,
        "pathParameters": _path_parameters(resource, r.path) if resource else None,
        "stageVariables": stage_variables,
        "requestContext": context,
        "body": _b64(r.body) if isinstance(r.body, bytes) else r.body,
        "isBase64Encoded": isinstance(r.body, bytes),
    }


def _payload_2(method: str, r: _Request, route: str, host: str, clock: Clock) -> dict[str, Any]:
    """What HTTP APIs and function URLs share. `cookies`, `queryStringParameters` and `body` are missing, not null,
    when the request has none (captured events in github.com/aws-powertools/powertools-lambda-python, tests/events:
    lambdaFunctionUrlEvent.json, apiGatewayProxyV2Event_GET.json)."""
    headers = r.lowered()
    cookies = [c.strip() for k, v in headers if k == "cookie" for c in v.split(";")]
    event: dict[str, Any] = {"version": "2.0", "routeKey": route, "rawPath": r.path, "rawQueryString": r.raw_query}
    if cookies:
        event["cookies"] = cookies
    event["headers"] = _commas([(k, v) for k, v in headers if k != "cookie"])
    if r.raw_query:
        event["queryStringParameters"] = _commas(r.query())
    event["requestContext"] = {
        "accountId": ACCOUNT,
        "apiId": "mockkit",
        "domainName": host,
        "domainPrefix": "mockkit",
        "http": {
            "method": method.upper(),
            "path": r.path,
            "protocol": "HTTP/1.1",
            "sourceIp": SOURCE_IP,
            "userAgent": r.header("user-agent"),
        },
        "requestId": "mockkit",
        "routeKey": route,
        "stage": "$default",
        "time": _when(clock),
        "timeEpoch": clock.millis(),
    }
    if r.body is not None:
        event["body"] = _b64(r.body) if isinstance(r.body, bytes) else r.body
    event["isBase64Encoded"] = isinstance(r.body, bytes)
    return event


def http_api(
    method: str,
    target: str = "/",
    *,
    json: Any = None,
    body: str | bytes | None = None,
    headers: Values | None = None,
    query: Values | None = None,
    route: str = "$default",
    stage_variables: dict[str, str] | None = None,
    authorizer: dict | None = None,
    region: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """An API Gateway HTTP API request (payload 2.0). `route="GET /orders/{id}"` fills `pathParameters`;
    `authorizer={"jwt": {"claims": {...}, "scopes": [...]}}` is what a JWT authorizer adds.
    https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-develop-integrations-lambda.html"""
    host = f"mockkit.execute-api.{_region(region)}.amazonaws.com"
    r = _request(target, json, body, headers, query, host)
    event = _payload_2(method, r, route, host, clock or Clock())
    if route != "$default":
        verb, _, template = route.partition(" ")
        if verb not in ("ANY", method.upper()) or not template.startswith("/"):
            raise MockError(f"route {route!r} does not take {method.upper()}: write it as '{method.upper()} /path'")
        params = _path_parameters(template, r.path)
        if params:
            event["pathParameters"] = params
    if stage_variables is not None:
        event["stageVariables"] = stage_variables
    if authorizer is not None:
        event["requestContext"]["authorizer"] = authorizer
    return event


def function_url(
    method: str,
    target: str = "/",
    *,
    json: Any = None,
    body: str | bytes | None = None,
    headers: Values | None = None,
    query: Values | None = None,
    iam: dict | None = None,
    region: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """A Lambda function URL request; `iam={"userArn": ...}` is the caller of a URL with the AWS_IAM auth type.
    https://docs.aws.amazon.com/lambda/latest/dg/urls-invocation.html"""
    host = f"mockkit.lambda-url.{_region(region)}.on.aws"
    r = _request(target, json, body, headers, query, host)
    event = _payload_2(method, r, "$default", host, clock or Clock())
    event["requestContext"].update(authentication=None, authorizer=None if iam is None else {"iam": iam})
    return {**event, "pathParameters": None, "stageVariables": None}


ALB_TEXT = ("application/json", "application/javascript", "application/xml")  # and text/*


def alb(
    method: str,
    target: str = "/",
    *,
    json: Any = None,
    body: str | bytes | None = None,
    headers: Values | None = None,
    query: Values | None = None,
    multi_value: bool = False,
    region: str | None = None,
) -> dict[str, Any]:
    """An Application Load Balancer request; `multi_value=True` is a target group with multi-value headers on. As on
    AWS, query values stay URL-encoded, a repeated name keeps its last value without `multi_value`, and a body whose
    content type is not text, JSON, JavaScript or XML (or that has a content-encoding) arrives in Base64.
    https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html"""
    where = _region(region)
    r = _request(target, json, body, headers, query, f"mockkit-1.{where}.elb.amazonaws.com")
    kind = r.header("content-type").partition(";")[0].strip().lower()
    as_text = not r.header("content-encoding") and (kind.startswith("text/") or kind in ALB_TEXT)
    data = r.body.encode() if isinstance(r.body, str) else r.body or b""
    sent = _lists(r.lowered())
    asked = _lists([(k, v) for k, _, v in (q.partition("=") for q in r.raw_query.split("&") if q)])
    event: dict[str, Any] = {
        "requestContext": {
            "elb": {
                "targetGroupArn": f"arn:aws:elasticloadbalancing:{where}:{ACCOUNT}:targetgroup/mockkit/6d0ecf831eec9f09"
            }
        },
        "httpMethod": method.upper(),
        "path": r.path,
    }
    if multi_value:
        event.update(multiValueQueryStringParameters=asked, multiValueHeaders=sent)
    else:
        event["queryStringParameters"] = {k: vs[-1] for k, vs in asked.items()}
        event["headers"] = {k: vs[-1] for k, vs in sent.items()}
    event["body"] = data.decode() if as_text or not data else _b64(data)
    event["isBase64Encoded"] = bool(data) and not as_text
    return event


# -- the answer to an HTTP request -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Response:
    """What the client gets. `headers` ignores case (`.getlist("set-cookie")` for a header sent several times)."""

    status: int
    headers: Headers
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self) -> Any:
        return jsonlib.loads(self.body)

    def __repr__(self) -> str:
        shown = self.body[:200].decode("utf-8", "replace")
        return f"Response({self.status}, {shown!r}{'...' if len(self.body) > 200 else ''})"


@dataclass(frozen=True)
class _Endpoint:
    name: str
    on_aws: str  # what the client gets for an answer in another format
    source: str
    infers: bool = False  # payload 2.0: an answer without statusCode is a 200 with the answer as its body
    needs: tuple[str, ...] = ("statusCode",)


ENDPOINTS = {
    "rest_api": _Endpoint(
        "an API Gateway REST API",
        "the client gets 502 Bad Gateway",
        "https://docs.aws.amazon.com/apigateway/latest/developerguide/set-up-lambda-proxy-integrations.html",
    ),
    # 500 for an HTTP API: measured on AWS on 2026-10-19 in https://github.com/floci-io/floci/pull/5985
    "http_api": _Endpoint(
        "an API Gateway HTTP API",
        "the client gets 500 Internal Server Error, or an answer without that part",
        "https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-develop-integrations-lambda.html",
        infers=True,
    ),
    "function_url": _Endpoint(
        "a function URL",
        "the client gets a 5XX status",
        "https://docs.aws.amazon.com/lambda/latest/dg/urls-invocation.html",
        infers=True,
    ),
    "alb": _Endpoint(
        "an Application Load Balancer",
        "the client gets 502 Bad Gateway (LambdaInvalidResponse in the access log)",
        "https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html",
        needs=("statusCode", "isBase64Encoded"),
    ),
}


def _endpoint(event: Any) -> str | None:
    """Which HTTP front door an event comes from; None for any other event."""
    context = event.get("requestContext") if isinstance(event, dict) else None
    if not isinstance(context, dict):
        return None
    if "elb" in context:
        return "alb"
    if "http" in context:
        return "function_url" if ".lambda-url." in context.get("domainName", "") else "http_api"
    return "rest_api" if "httpMethod" in event else None


def _bad_part(answer: Any, kind: str, multi_value: bool) -> str | None:
    """The first part of an answer that is not in the documented format, in words, or None."""
    if not isinstance(answer, dict):
        return f"it is {type(answer).__name__}, not an object with a statusCode"
    for name in ENDPOINTS[kind].needs:
        if name not in answer:
            return f"{name} is missing"
    status = answer["statusCode"]
    if ENDPOINTS[kind].infers and isinstance(status, str) and status.isdecimal():
        status = int(status)  # an HTTP API takes "201" (same measurement as the 500 above)
    if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
        return f"statusCode is {answer['statusCode']!r}, not a whole number from 100 to 599"
    if kind == "alb":
        wanted = "multiValueHeaders" if multi_value else "headers"
        if wanted not in answer:
            return f"{wanted} is missing"
    headers = answer.get("headers") or {}
    if not isinstance(headers, dict):
        return f"headers is {type(headers).__name__}, not an object"
    for k, v in headers.items():
        if not isinstance(v, str):
            return f"header {k!r} is {type(v).__name__}, not text"
    if kind in ("rest_api", "alb"):
        lists = answer.get("multiValueHeaders") or {}
        if not isinstance(lists, dict) or not all(_texts(v) for v in lists.values()):
            return "multiValueHeaders is not an object of lists of text"
    elif not _texts(answer.get("cookies") or []):
        return "cookies is not a list of text"
    body, encoded = answer.get("body"), answer.get("isBase64Encoded", False)
    if body is not None and not isinstance(body, str):
        return f"body is {type(body).__name__}, not text (json.dumps it)"
    if not isinstance(encoded, bool):
        return f"isBase64Encoded is {encoded!r}, not true or false"
    if encoded:
        try:
            base64.b64decode(body or "", validate=True)
        except ValueError:
            return "isBase64Encoded is true and the body is not Base64"
    return None


def _texts(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _number(v: Any) -> int | float:
    """The Lambda runtime for Python writes a Decimal as a number
    (github.com/aws/aws-lambda-python-runtime-interface-client, lambda_runtime_marshaller.py)."""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    raise TypeError(f"Object of type {type(v).__name__} is not JSON serializable")


def response(event: dict, answer: Any) -> Response:
    """The HTTP response AWS makes of a handler's `answer` to `event`; an answer in another format is an error."""
    kind = _endpoint(event)
    if kind is None:
        raise MockError("sources.response needs the event of an HTTP request (rest_api, http_api, function_url, alb)")
    door = ENDPOINTS[kind]
    try:
        answer = jsonlib.loads(jsonlib.dumps(answer, default=_number))
    except (TypeError, ValueError) as e:
        raise MockError(f"Lambda cannot turn the handler's answer into JSON: {e}") from None
    if door.infers and not (isinstance(answer, dict) and "statusCode" in answer):
        # AWS documents a text answer of an HTTP API as the body itself, and of a function URL as JSON, in quotes
        plain = isinstance(answer, str) and kind == "http_api"
        text = answer if plain else jsonlib.dumps(answer, ensure_ascii=False)
        return Response(200, Headers([("content-type", "application/json")]), text.encode())
    multi_value = "multiValueHeaders" in event
    bad = _bad_part(answer, kind, multi_value)
    if bad:
        raise MockError(f"{door.name} cannot use the handler's answer: {bad}. On AWS {door.on_aws}. {door.source}")
    headers = Headers()
    single, lists = answer.get("headers") or {}, answer.get("multiValueHeaders") or {}
    if kind == "alb":  # one or the other, by the target group's setting
        single, lists = ({}, lists) if multi_value else (single, {})
    if kind in ("rest_api", "alb"):
        for k, vs in lists.items():
            for v in vs:
                headers.add(k, v)
    for k, v in single.items():
        if v not in headers.getlist(k):
            headers.add(k, v)
    if door.infers:
        for c in answer.get("cookies") or []:
            headers.add("set-cookie", c)
    body = answer.get("body") or ""
    data = base64.b64decode(body) if answer.get("isBase64Encoded") else body.encode()
    return Response(int(answer["statusCode"]), headers, data)


def _name(handler: Callable[..., Any]) -> str:
    return str(getattr(handler, "__name__", "function"))


def invoke(
    kit: Kit,
    handler: Callable[..., Any],
    event: dict,
    *,
    function_name: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    policy: Any = None,
) -> Any:
    """See `Kit.invoke`."""
    c = Consumer("invoke", "", handler, timeout=timeout, function_name=function_name or _name(handler))
    region, started = event_region(event), kit.clock.now()
    context = LambdaContext(c, region, next(_REQUESTS), kit.clock, started)
    with kit.as_role(policy, c.function_name), lambda_env(context, region):
        value = handler(jsonlib.loads(jsonlib.dumps(event)), context)
    if inspect.iscoroutine(value):
        value.close()
        raise MockError("the handler returned a coroutine: AWS Lambda calls a plain function")
    if (kit.clock.now() - started).total_seconds() > timeout:
        raise TimeoutError(f"Task timed out after {timeout:.2f} seconds")
    return response(event, value) if _endpoint(event) else value


# -- S3 --------------------------------------------------------------------------------------------------------------
S3_EVENTS = (
    "ObjectCreated:Put",
    "ObjectCreated:Post",
    "ObjectCreated:Copy",
    "ObjectCreated:CompleteMultipartUpload",
    "ObjectRemoved:Delete",
    "ObjectRemoved:DeleteMarkerCreated",
)


def s3(
    event_name: str,
    bucket: str,
    key: str,
    *,
    size: int = 0,
    etag: str = "d41d8cd98f00b204e9800998ecf8427e",
    version_id: str | None = None,
    upload_id: str = "mockkit",
    region: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """An S3 event notification, version 2.7, for one of `S3_EVENTS`. `size` and `etag` are those of a created object;
    a removed one has neither. `version_id` is for a bucket with versioning: a delete marker always has one.
    https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-content-structure.html"""
    name = event_name.removeprefix("s3:")
    if name not in S3_EVENTS:
        raise MockError(f"S3 event {event_name!r}: use one of {', '.join(S3_EVENTS)}")
    if name.endswith("DeleteMarkerCreated") and version_id is None:
        raise MockError("a delete marker exists only in a bucket with versioning: give version_id=, the marker's id")
    clock = clock or Clock()
    obj: dict[str, Any] = {"key": quote_plus(key, safe="/")}
    if name.startswith("ObjectCreated:"):
        obj.update(size=size, eTag=etag.strip('"'))
    if version_id is not None:
        obj["versionId"] = version_id
    if name == "ObjectCreated:Copy":
        obj["hasObjectAnnotation"] = False
    obj["sequencer"] = f"{SEQUENCER_BASE + clock.sequence():018X}"
    owner = {"principalId": "EXAMPLE"}
    record: dict[str, Any] = {
        "eventVersion": "2.7",
        "eventSource": "aws:s3",
        "awsRegion": _region(region),
        "eventTime": clock.iso(),
        "eventName": name,
        "userIdentity": {"principalId": "EXAMPLE"},
        "requestParameters": {"sourceIPAddress": "127.0.0.1"},
        "responseElements": {"x-amz-request-id": "EXAMPLE", "x-amz-id-2": "EXAMPLE"},
        "s3": {
            "s3SchemaVersion": "1.0",
            "configurationId": "mockkit",
            "bucket": {"name": bucket, "ownerIdentity": owner, "arn": f"arn:aws:s3:::{bucket}"},
            "object": obj,
        },
    }
    if name == "ObjectCreated:CompleteMultipartUpload":
        record["multipartUploadEventData"] = {"uploadId": upload_id}
    return {"Records": [record]}


def s3_test_event(bucket: str, *, clock: Clock | None = None) -> dict[str, Any]:
    """What S3 sends once when a notification is configured: it has no `Records`."""
    return {
        "Service": "Amazon S3",
        "Event": "s3:TestEvent",
        "Time": (clock or Clock()).iso(),
        "Bucket": bucket,
        "RequestId": "EXAMPLE",
        "HostId": "EXAMPLE",
    }


# -- schedules -------------------------------------------------------------------------------------------------------
def scheduled_rule(name: str, *, region: str | None = None, clock: Clock | None = None) -> dict[str, Any]:
    """What an EventBridge rule with a schedule sends."""
    where = _region(region)
    return {
        "version": "0",
        "id": "00000000-0000-4000-8000-000000000001",
        "detail-type": "Scheduled Event",
        "source": "aws.events",
        "account": ACCOUNT,
        "time": (clock or Clock()).iso(millis=False),
        "region": where,
        "resources": [f"arn:aws:events:{where}:{ACCOUNT}:rule/{name}"],
        "detail": {},
    }


def scheduler(
    name: str, *, input: Any = None, group: str = "default", region: str | None = None, clock: Clock | None = None
) -> Any:
    """What EventBridge Scheduler sends to a function: the `input` you gave the schedule, with the
    `<aws.scheduler...>` words filled in, or, for a schedule made without one, an event whose `detail` is the text
    "{}". The console gives a schedule with no payload the empty event: `input={}`.
    https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-context-attributes.html"""
    where, clock = _region(region), clock or Clock()
    arn, now = f"arn:aws:scheduler:{where}:{ACCOUNT}:schedule/{group}/{name}", clock.iso(millis=False)
    if input is None:
        event = scheduled_rule(name, region=region, clock=clock)
        return {**event, "source": "aws.scheduler", "resources": [arn], "detail": "{}"}
    text = jsonlib.dumps(input)
    words = {"schedule-arn": arn, "scheduled-time": now, "execution-id": "mockkit", "attempt-number": "1"}
    for word, value in words.items():
        text = text.replace(f"<aws.scheduler.{word}>", value)
    return jsonlib.loads(text)


def tick(story: Story, name: str, at: datetime | None, input: Any) -> None:
    """See `Story.tick`."""
    wanted = [name] if ":" in name else [f"schedule:{name}", f"scheduler:{name}"]
    sources = list(dict.fromkeys(c.source for c in story._consumers if c.source in wanted))
    if not sources:
        raise MockError(
            f"story.tick({name!r}): no story.on('schedule:{name.partition(':')[2] or name}', ...) before it"
        )
    if at is not None:
        story.kit.clock.set(at)
    for source in sources:
        kind, _, rule = source.partition(":")
        if kind == "scheduler":
            event = scheduler(rule, input=input, clock=story.kit.clock)
        else:
            event = scheduled_rule(rule, clock=story.kit.clock) if input is None else input
        story._sent(Message(source, event, jsonlib.dumps(event)))
    story._after_when()


# -- stream records --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Change:
    """One write to a DynamoDB item, in plain JSON: `new` alone is an insert, `old` alone a removal, both a change."""

    old: dict | None = None
    new: dict | None = None


VIEWS = ("NEW_AND_OLD_IMAGES", "NEW_IMAGE", "OLD_IMAGE", "KEYS_ONLY")
STREAM_SEQUENCE = 4421584500000000017450439091
MOTO_SHARD = "shardId-00000001541626099285-f35f62ef"  # DynamoDB: moto keeps one shard per table


def _typed(item: dict) -> dict[str, Any]:
    """Plain values -> DynamoDB's typed JSON as an event carries it: binary in Base64, sets in a fixed order."""
    from boto3.dynamodb.types import TypeSerializer

    from .aws import _decimals

    def wire(av: dict) -> dict:
        kind, v = next(iter(av.items()))
        if kind == "M":
            v = {k: wire(x) for k, x in v.items()}
        elif kind == "L":
            v = [wire(x) for x in v]
        elif kind == "B":
            v = _b64(v)
        elif kind in ("SS", "NS", "BS"):
            v = sorted(_b64(x) if kind == "BS" else x for x in v)
        return {kind: v}

    to_ddb = TypeSerializer()
    return {k: wire(to_ddb.serialize(_decimals(v))) for k, v in item.items()}


def _bytes(typed: dict[str, Any]) -> int:
    """The size of typed attributes, names included, as DynamoDB counts it (its samples: 26, 59 and 38 bytes).
    https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CapacityUnitCalculations.html"""

    def value(av: dict) -> int:
        kind, v = next(iter(av.items()))
        if kind == "N":
            return (len(Decimal(v).normalize().as_tuple().digits) + 1) // 2 + 1
        if kind in ("S", "B"):
            return len(v.encode()) if kind == "S" else len(base64.b64decode(v))
        if kind in ("SS", "NS", "BS"):
            return sum(value({kind[0]: x}) for x in v)
        if kind == "L":
            return 3 + sum(1 + value(x) for x in v)
        return 3 + _bytes(v) + len(v) if kind == "M" else 1

    return sum(len(name.encode()) + value(av) for name, av in typed.items())


def _change_record(
    arn: str, keys: dict, old: dict | None, new: dict | None, view: str, sequence: str, clock: Clock
) -> dict[str, Any]:
    """One DynamoDB Streams record from typed keys and images."""
    images = {}
    if new is not None and view in ("NEW_AND_OLD_IMAGES", "NEW_IMAGE"):
        images["NewImage"] = new
    if old is not None and view in ("NEW_AND_OLD_IMAGES", "OLD_IMAGE"):
        images["OldImage"] = old
    return {
        "eventID": hashlib.md5(f"{arn}{sequence}".encode(), usedforsecurity=False).hexdigest(),
        "eventName": "INSERT" if old is None else "REMOVE" if new is None else "MODIFY",
        "eventVersion": "1.1",
        "eventSource": "aws:dynamodb",
        "awsRegion": arn.split(":")[3],
        "dynamodb": {
            "ApproximateCreationDateTime": int(clock.timestamp()),
            "Keys": keys,
            **images,
            "SequenceNumber": sequence,
            "SizeBytes": sum(_bytes(x) for x in (keys, *images.values())),
            "StreamViewType": view,
        },
        "eventSourceARN": arn,
    }


def dynamodb_stream(
    table: str,
    *changes: Change,
    key: str = "pk",
    sort: str | None = None,
    view: str = "NEW_AND_OLD_IMAGES",
    region: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """A batch of DynamoDB Streams records, one per `Change`, in order. `view` is the table's StreamViewType.
    https://docs.aws.amazon.com/lambda/latest/dg/with-ddb.html"""
    if view not in VIEWS:
        raise MockError(f"view is one of {', '.join(VIEWS)}, not {view!r}")
    clock = clock or Clock()
    arn = f"arn:aws:dynamodb:{_region(region)}:{ACCOUNT}:table/{table}/stream/2026-01-01T00:00:00.000"
    records = []
    for c in changes:
        if c.old == c.new:  # "DynamoDB Streams does not write a stream record for that operation" (Streams.html)
            raise MockError(f"{c}: DynamoDB writes no stream record when nothing changes")
        old, new = (None if x is None else _typed(x) for x in (c.old, c.new))
        item = new if new is not None else old or {}
        names = [n for n in (key, sort) if n is not None]
        missing = [n for n in names if n not in item]
        if missing:
            raise MockError(f"{c}: no key attribute {missing[0]!r} in the item (say key= and sort=)")
        sequence = str(STREAM_SEQUENCE + clock.sequence())
        records.append(_change_record(arn, {n: item[n] for n in names}, old, new, view, sequence, clock))
    return {"Records": records}


def _kinesis_record(
    stream: str, data: str | bytes, key: str, shard: str, sequence: str, region: str, clock: Clock
) -> dict[str, Any]:
    return {
        "kinesis": {
            "kinesisSchemaVersion": "1.0",
            "partitionKey": key,
            "sequenceNumber": sequence,
            "data": _b64(data),
            "approximateArrivalTimestamp": clock.timestamp(),
        },
        "eventSource": "aws:kinesis",
        "eventVersion": "1.0",
        "eventID": f"{shard}:{sequence}",
        "eventName": "aws:kinesis:record",
        "invokeIdentityArn": f"arn:aws:iam::{ACCOUNT}:role/mockkit",
        "awsRegion": region,
        "eventSourceARN": f"arn:aws:kinesis:{region}:{ACCOUNT}:stream/{stream}",
    }


def kinesis(
    stream: str,
    *data: Any,
    partition_key: str = "1",
    shard: int = 0,
    region: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """A batch of Kinesis records from one shard. Bytes and text are sent as they are, anything else as JSON; the
    handler gets them in Base64. https://docs.aws.amazon.com/lambda/latest/dg/with-kinesis.html"""
    clock = clock or Clock()
    records = []
    for d in data:
        raw = d if isinstance(d, (bytes, str)) else jsonlib.dumps(d)
        number = str(STREAM_SEQUENCE + clock.sequence())
        name = f"shardId-{shard:012d}"
        records.append(_kinesis_record(stream, raw, partition_key, name, number, _region(region), clock))
    return {"Records": records}


_READ: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()  # moto's stream shard -> records handed over
_READING = threading.Lock()


def _moto_tables(region: str | None = None) -> Iterator[Any]:
    models = sys.modules.get("moto.dynamodb.models")
    for regions in list(models.dynamodb_backends.values()) if models else []:
        for where, backend in list(regions.items()):
            if region is None or where == region:
                yield from list(backend.tables.values())


def _new_changes(region: str, clock: Clock) -> list[Message]:
    """The records moto put on its table streams since the last look."""
    out = []
    with _READING:
        for table in _moto_tables(region):
            shard = table.stream_shard
            if shard is None:
                continue
            fresh = shard.items[_READ.get(shard, 0) :]
            _READ[shard] = len(shard.items)
            arn = f"{table.table_arn}/stream/{table.latest_stream_label}"
            for item in fresh:
                raw = item.record
                d = jsonlib.loads(
                    jsonlib.dumps({k: raw["dynamodb"].get(k) for k in ("Keys", "OldImage", "NewImage")}, default=_b64)
                )
                view = raw["dynamodb"]["StreamViewType"]
                old, new = d["OldImage"], d["NewImage"]
                if view == "NEW_AND_OLD_IMAGES" and old == new:
                    continue  # moto writes a record for a write that changes nothing, DynamoDB does not
                # moto leaves out the images the view does not have; eventName still says which there were
                old = old or (None if raw["eventName"] == "INSERT" else {})
                new = new or (None if raw["eventName"] == "REMOVE" else {})
                record = _change_record(arn, d["Keys"], old, new, view, raw["dynamodb"]["SequenceNumber"], clock)
                text = f"{record['eventName']} {jsonlib.dumps(d['Keys'])}"
                out.append(Message(f"dynamodb:{table.name}", {"Records": [record]}, text))
    return out


def stream_messages(service: str, operation: str, p: dict, answer: dict, region: str, clock: Clock) -> list[Message]:
    """The stream records a successful DynamoDB or Kinesis call made, one message each (see `events.sent`)."""
    if service == "dynamodb":
        return _new_changes(region, clock)
    if operation == "PutRecord":
        pairs = [(p, answer)]
    elif operation == "PutRecords":
        pairs = list(zip(p["Records"], answer.get("Records", []), strict=False))
    else:
        return []
    stream = p.get("StreamName") or str(p.get("StreamARN", "")).rpartition("/")[2]
    out = []
    for sent, got in pairs:
        if got.get("ErrorCode"):  # PutRecords succeeds even when single records fail
            continue
        shard, number = got.get("ShardId", "shardId-000000000000"), got.get("SequenceNumber", "1")
        data = sent["Data"] if isinstance(sent["Data"], (bytes, str)) else bytes(sent["Data"])
        record = _kinesis_record(stream, data, sent["PartitionKey"], shard, number, region, clock)
        text = data if isinstance(data, str) else data.decode("utf-8", "replace")
        out.append(Message(f"kinesis:{stream}", {"Records": [record]}, text))
    return out


# -- stream delivery -------------------------------------------------------------------------------------------------
def stream_consumer(
    story: Story,
    source: str,
    text: str,
    handler: Callable[..., Any],
    *,
    batch_size: int | None,
    report_batch_item_failures: bool | None,
    timeout: float | None,
    function_name: str | None,
    retries: int | None,
    bisect_on_error: bool | None,
    on_failure: str | None,
) -> StreamConsumer:
    """The consumer `story.on("dynamodb:..." or "kinesis:...")` registers. It starts at the records written from now
    on (StartingPosition LATEST)."""
    # numbers: https://docs.aws.amazon.com/lambda/latest/api/API_CreateEventSourceMapping.html
    if batch_size is not None and not 1 <= batch_size <= 10000:
        raise ValueError(f"batch_size must be 1 to 10000, not {batch_size}")
    if retries is not None and not 0 <= retries <= 10000:
        raise ValueError(f"retries must be 0 to 10000 for a stream (leave it out for no limit), not {retries}")
    if timeout is not None and not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be above 0 and at most {MAX_TIMEOUT} seconds, not {timeout}")
    if (on_failure or "").endswith(".fifo"):  # services-ddb-params.html, DestinationConfig: "Standard Amazon SQS queue"
        raise ValueError(f"story.on({source!r}): on_failure takes a standard queue, not {on_failure!r}")
    kind, _, name = source.partition(":")
    if kind == "dynamodb":
        if "dynamodb" not in story.kit.moto:
            raise MockError(
                f"story.on({source!r}) reads the table's stream from moto: @pytest.mark.mockkit(moto=['dynamodb']). "
                "Without moto, call the handler with mockkit.invoke(handler, sources.dynamodb_stream(...))"
            )
        with _READING:
            for table in _moto_tables():
                if table.name != name:
                    continue
                if table.stream_shard is None:
                    raise MockError(f"table {name!r} has no stream: create it with mockkit.table(..., stream=True)")
                _READ[table.stream_shard] = len(table.stream_shard.items)
    return StreamConsumer(
        source,
        text,
        handler,
        poller=True,
        runtime=True,
        batch_size=batch_size or 100,
        report_batch_item_failures=bool(report_batch_item_failures),
        timeout=timeout or DEFAULT_TIMEOUT,
        wall_timeout=timeout is not None,
        function_name=function_name or _name(handler),
        # not a rule: so many receives of a record are its retries and its splits, no endless loop (Story._count)
        max_receive_count=(retries or 0) + 40,
        limit=retries,
        bisect=bool(bisect_on_error),
        on_failure=on_failure,
    )


def deliver(story: Story, c: StreamConsumer, batch: list[Message], times: int = 1) -> Result[Any]:
    """Hand `batch`, and what else waits for `c`, to its function as Lambda does (`flow.Shards`); every run is its own
    step. With story.delivery = "manual" only the next batch of the first message's shard, `times` times."""
    from .story import Result, Step

    known = c.shards.left()
    for m in batch + story._waiting.take(c, sys.maxsize):
        if m not in known:  # with "manual", a batch that failed waits in both places
            c.shards.add(_shard(m), m)
    result: Result[Any] = Result(Step("When", c.text), story)
    if c.running:  # written by the function itself, under "at_once": its turn comes after the batch that runs now
        return result
    ran: list[tuple[str, list[Message], bool]] = []  # shard, the records it is done with, did all go well
    lost: list[str] = []

    def invoke(shard: str, records: list[Message]) -> int | None:
        nonlocal result
        result, handled = story._receive(c, records)
        ran.append((shard, handled, len(handled) == len(records)))
        return None if result._error is not None else len(handled)

    def gone(d: Dropped | None) -> None:
        if d is not None and (d.blocked or c.on_failure is None):
            lost.append(_lost(c, d))
        elif d is not None:
            record = _failure_message(c, d, story)
            story._moto(record, "put")
            story._dead.setdefault(str(c.on_failure), []).append(record)
            with story._inside(result._step):
                story._send(record)

    c.running = True
    try:
        if story._delivery == "manual":
            shard = _shard(batch[0])
            for _ in range(times):
                if ran and ran[-1][2]:  # it went well: the same records once more
                    c.shards.first(shard, ran[-1][1])
                elif ran and not c.shards.failed.get(shard):  # out of retries
                    break
                gone(c.shards.run(shard, invoke, c))
        else:
            for d in c.shards.run_all(invoke, c):
                gone(d)
            if story._delivery == "twice":
                for shard, handled, _ in list(ran):
                    for m in handled:
                        c.shards.add(shard, m)
                for d in c.shards.run_all(invoke, c):
                    gone(d)
    finally:
        c.running = False
        if story._delivery == "manual":
            story._waiting.put_first(c.shards.left(), c)
    if lost:
        err = MockError("\n".join(lost))
        story._fail(result._step, err)
        raise err from result._error
    return result


def _shard(m: Message) -> str:
    return str(m.event["Records"][0]["eventID"]).partition(":")[0] if m.source.startswith("kinesis:") else MOTO_SHARD


def _lost(c: StreamConsumer, d: Dropped) -> str:
    history = "".join(f"\n  {line}" for line in d.records[0].history)
    if d.blocked:
        return (
            f"shard {d.shard} of {c.source!r} is blocked: {len(d.records)} record(s) failed {d.tries} times, and "
            f"{len(c.shards.records[d.shard])} more wait behind them. Lambda tries again until the records expire; "
            f"story.on(..., retries=..., on_failure=...) limits that{history}"
        )
    return (
        f"{len(d.records)} record(s) of {c.source!r} are lost: they failed {d.tries} times with retries={c.limit}. "
        f"story.on(..., on_failure='a-queue') keeps a note of them{history}"
    )


def _failure_message(c: StreamConsumer, d: Dropped, story: Story) -> Message:
    """The invocation record Lambda sends to an SQS on-failure destination: where the records are, not the records.
    https://docs.aws.amazon.com/lambda/latest/dg/services-dynamodb-errors.html, kinesis-on-failure-destination.html"""
    records = [m.event["Records"][0] for m in d.records]
    region, arn = records[0]["awsRegion"], records[0]["eventSourceARN"]
    is_ddb, clock = "dynamodb" in records[0], story.kit.clock

    def arrived(r: dict) -> str:
        s = r["dynamodb"]["ApproximateCreationDateTime"] if is_ddb else r["kinesis"]["approximateArrivalTimestamp"]
        return Clock(datetime.fromtimestamp(s, timezone.utc)).iso(millis=not is_ddb)

    context = LambdaContext(c, region, c.request, clock, clock.now())
    note = {
        "requestContext": {
            "requestId": context.aws_request_id,
            "functionArn": context.invoked_function_arn,
            "condition": "RetryAttemptsExhausted",
            "approximateInvokeCount": d.tries,
        },
        "responseContext": {"statusCode": 200, "executedVersion": "$LATEST", "functionError": "Unhandled"},
        "version": "1.0",
        "timestamp": clock.iso(),
        "DDBStreamBatchInfo" if is_ddb else "KinesisBatchInfo": {
            "shardId": d.shard,
            "startSequenceNumber": sequence_number(records[0]),
            "endSequenceNumber": sequence_number(records[-1]),
            "approximateArrivalOfFirstRecord": arrived(records[0]),
            "approximateArrivalOfLastRecord": arrived(records[-1]),
            "batchSize": len(records),
            "streamArn": arn,
        },
    }
    return to_queue(str(c.on_failure), jsonlib.dumps(note), {}, next(story._requests), region, clock)
