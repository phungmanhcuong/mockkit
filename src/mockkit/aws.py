"""JSON stubs for every boto3/botocore client.

Hooks the same two botocore events Stubber uses (`before-parameter-build` to see the request, `before-call` to
return the response), but on every client: `BaseClient._make_api_call` is wrapped only to attach the handlers.
Request validation, the DynamoDB resource layer and modeled exceptions keep working because botocore still runs
them. Stub responses are checked against the botocore output shape, so a typo or a wrong type fails the test.
"""

from __future__ import annotations

import base64
import copy
import difflib
import functools
import io
import itertools
import json
import re
import threading
import weakref
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import botocore.session
from boto3.dynamodb.types import TypeSerializer
from botocore.awsrequest import AWSResponse
from botocore.client import BaseClient
from botocore.exceptions import UnknownServiceError
from botocore.model import OperationModel, ServiceModel, Shape
from botocore.response import StreamingBody
from botocore.utils import parse_timestamp
from botocore.validate import ParamValidator

from .spec import MockError, available, matches, prepare, unused

_SER = TypeSerializer()
_SESSION = botocore.session.get_session()
_IDS = itertools.count()


def _decimals(v: Any) -> Any:
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _decimals(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_decimals(x) for x in v]
    return v


def to_wire(shape: Shape | None, value: Any, plain: bool = False, streaming: str | None = None) -> Any:
    """JSON value -> what botocore's parser would return: datetimes, bytes, StreamingBody, typed AttributeValues."""
    if shape is None or value is None:
        return value
    if plain and shape.name == "AttributeValue":
        return _SER.serialize(_decimals(value))
    t = shape.type_name
    if t == "structure" and isinstance(value, dict):
        out = {}
        for k, v in value.items():
            m = shape.members.get(k)
            if k == streaming and m is not None:
                data = v.encode() if isinstance(v, str) else json.dumps(v).encode()
                out[k] = StreamingBody(io.BytesIO(data), len(data))
            else:
                out[k] = to_wire(m, v, plain)
        return out
    if t == "list" and isinstance(value, list):
        return [to_wire(shape.member, v, plain) for v in value]
    if t == "map" and isinstance(value, dict):
        return {k: to_wire(shape.value, v, plain) for k, v in value.items()}
    if t == "timestamp" and isinstance(value, (str, int, float)):
        return parse_timestamp(value)
    if t == "blob" and isinstance(value, str):
        return base64.b64decode(value)
    if t == "blob" and isinstance(value, (dict, list)):  # JSON written inline, e.g. a Lambda Payload
        return json.dumps(value).encode()
    return value


def to_json(shape: Shape | None, value: Any) -> Any:
    """Inverse of to_wire for recording: datetimes -> ISO, bytes -> base64, streams -> JSON or text."""
    if isinstance(value, StreamingBody):
        data = value.read()
        try:
            return json.loads(data)
        except ValueError:
            return data.decode("utf-8", "replace")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        try:
            doc = json.loads(value)
            if isinstance(doc, (dict, list)):
                return doc
        except ValueError:
            pass
        return base64.b64encode(value).decode()
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        members: dict[str, Shape] | None = getattr(shape, "members", None)
        if members is not None:
            return {k: to_json(members.get(k), v) for k, v in value.items()}
        return {k: to_json(getattr(shape, "value", None), v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_json(getattr(shape, "member", None), v) for v in value]
    return value


def mismatch(expected: Any, actual: Any, path: str = "match") -> str:
    """First place where a stub's `match` differs from the request."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path}: expected an object, request has {actual!r}"
        for k, v in expected.items():
            if k not in actual:
                return f"{path}.{k}: not in the request"
            if not matches(v, actual[k]):
                return mismatch(v, actual[k], f"{path}.{k}")
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        for i, (a, b) in enumerate(zip(expected, actual, strict=True)):
            if not matches(a, b):
                return mismatch(a, b, f"{path}[{i}]")
    return f"{path}: stub wants {expected!r}, request has {actual!r}"


GENERIC_ERRORS = {
    "ThrottlingException",
    "ValidationException",
    "AccessDeniedException",
    "AccessDenied",
    "UnrecognizedClientException",
    "ExpiredTokenException",
    "InternalServerError",
    "InternalFailure",
    "ServiceUnavailable",
    "ServiceUnavailableException",
    "RequestLimitExceeded",
    "Throttling",
    "IncompleteSignature",
    "InvalidSignatureException",
    "MissingAuthenticationToken",
}


@functools.cache
def service_model(name: str) -> ServiceModel:
    try:
        return _SESSION.get_service_model(name)
    except UnknownServiceError:
        close = difflib.get_close_matches(name, _SESSION.get_available_services(), n=3)
        raise MockError(f"unknown AWS service {name!r}; did you mean {close}?") from None


def wire_response(e: dict, model: OperationModel, body: dict) -> dict:
    """Stub JSON -> parsed response, checked against the botocore output shape."""
    if model.output_shape is None:
        return {}
    streaming = model.output_shape.serialization.get("payload") if model.has_streaming_output else None
    parsed = to_wire(model.output_shape, body, bool(e.get("plain")), streaming)
    report = ParamValidator().validate(parsed, model.output_shape)
    if report.has_errors():
        raise MockError(
            f"{e['_src']}: response does not fit the botocore shape of "
            f"{model.service_model.service_name}.{model.name}:\n{report.generate_report()}"
        )
    return dict(parsed)


def check_entry(e: dict) -> None:
    """At load time: service, operation, match keys, error code and response shape must exist in the model."""
    sm = service_model(e["service"])
    if e["operation"] not in sm.operation_names:
        close = difflib.get_close_matches(e["operation"], sm.operation_names, n=3)
        raise MockError(f"{e['_src']}: {e['service']} has no operation {e['operation']!r}; did you mean {close}?")
    model = sm.operation_model(e["operation"])
    members = set(model.input_shape.members) if model.input_shape else set()
    bad = set(e.get("match", {})) - members
    if bad:
        raise MockError(f"{e['_src']}: match key(s) {sorted(bad)} are not parameters of {model.name}")
    if "error" in e:
        known = (
            {s.name for s in sm.error_shapes}
            | {s.error_code for s in sm.error_shapes if getattr(s, "error_code", None)}
            | GENERIC_ERRORS
        )
        if e["error"].get("code") not in known:
            close = difflib.get_close_matches(str(e["error"].get("code")), sorted(known), n=3)
            raise MockError(
                f"{e['_src']}: error code {e['error'].get('code')!r} is not an error of {e['service']}; "
                f"did you mean {close}?"
            )
    elif "from_document" not in e:
        wire_response(e, model, copy.deepcopy(e.get("response", {})))


def _meta(status: int) -> dict:
    return {"RequestId": "mockkit", "HTTPStatusCode": status, "HTTPHeaders": {}, "RetryAttempts": 0}


class AwsMock:
    """Serve AWS calls from stub entries. `record=True` lets calls through and keeps what came back."""

    max_calls = 1000

    def __init__(self, entries: list[dict] | None = None, record: bool = False):
        self.entries: list[dict] = []
        self.add(entries or [])
        self.record = record
        self.calls: list[dict] = []
        self.recorded: list[dict] = []
        self._uid = f"mockkit-{next(_IDS)}"
        self._lock = threading.Lock()
        self._clients: weakref.WeakSet = weakref.WeakSet()
        self._patch: Any = None

    def add(self, entries: list[dict]) -> None:
        n = len(self.entries)
        for i, e in enumerate(entries):
            check_entry(prepare(e, "aws", f"inline#aws[{n + i}]"))
            self.entries.append(e)

    # -- lifecycle -------------------------------------------------------------------------------------------
    def __enter__(self) -> AwsMock:
        original = BaseClient._make_api_call
        me = self

        def wrapper(client: BaseClient, operation_name: str, api_params: dict) -> Any:
            me._attach(client)
            return original(client, operation_name, api_params)

        self._patch = mock.patch.object(BaseClient, "_make_api_call", wrapper)
        self._patch.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._patch.stop()
        for c in list(self._clients):
            sid = c.meta.service_model.service_id.hyphenize()
            c.meta.events.unregister(f"before-parameter-build.{sid}", unique_id=self._uid + "p")
            c.meta.events.unregister("before-call.*.*", unique_id=self._uid + "c")
            c.meta.events.unregister("after-call.*.*", unique_id=self._uid + "r")

    def _attach(self, client: BaseClient) -> None:
        if client in self._clients:
            return
        ev = client.meta.events
        # same node as boto3's DynamoDB resource transforms ("before-parameter-build.dynamodb"), registered last,
        # so the stash sees the typed request botocore will send
        sid = client.meta.service_model.service_id.hyphenize()
        ev.register_last(f"before-parameter-build.{sid}", self._stash, unique_id=self._uid + "p")
        ev.register_first("before-call.*.*", self._respond, unique_id=self._uid + "c")
        if self.record:
            ev.register_last("after-call.*.*", self._keep, unique_id=self._uid + "r")
        self._clients.add(client)

    def unused(self) -> list[str]:
        return unused(self.entries)

    # -- handlers --------------------------------------------------------------------------------------------
    def _stash(self, params: dict, context: dict, **_: Any) -> None:
        context["mockkit_params"] = copy.deepcopy(params)

    def _respond(self, model: OperationModel, context: dict, **_: Any) -> Any:
        service, op = model.service_model.service_name, model.name
        # compare in JSON form (bytes -> JSON or base64, datetimes -> ISO), the form mock files and recordings use
        params = to_json(model.input_shape, context.get("mockkit_params", {}))
        self.calls.append({"service": service, "operation": op, "params": params})
        if len(self.calls) > self.max_calls:
            raise MockError(
                f"more than {self.max_calls} AWS calls in one test: a pagination or retry loop "
                f"that never ends? (raise AwsMock.max_calls if this is intended)"
            )
        if self.record:
            return None
        near = []
        with self._lock:
            for e in self.entries:
                if e["service"] == service and e["operation"] == op:
                    expected = e.get("match", {})
                    if e.get("plain"):
                        expected = to_json(model.input_shape, to_wire(model.input_shape, expected, plain=True))
                    if not available(e):
                        near.append(f"  {e['_src']}: used up (times={e['times']})")
                    elif matches(expected, params):
                        e["_used"] += 1
                        return self._build(e, model, params)
                    else:
                        near.append(f"  {e['_src']}: {mismatch(expected, params)}")
        others = sorted({f"{e['service']}.{e['operation']}" for e in self.entries} - {f"{service}.{op}"})
        raise MockError(
            f"no stub for {service}.{op}\n  params: {params}\n"
            + ("stubs for this operation:\n" + "\n".join(near) if near else "no stub for this operation")
            + (f"\nother stubs: {', '.join(others)}" if others else "")
        )

    def _build(self, e: dict, model: OperationModel, params: dict) -> tuple:
        plain = bool(e.get("plain"))
        if "error" in e:
            err = e["error"]
            status = int(err.get("status", 400))
            shape = model.service_model.shape_for_error_code(err["code"])
            parsed = to_wire(shape, dict(err.get("extra", {})), plain) if shape else dict(err.get("extra", {}))
            parsed["Error"] = {"Code": err["code"], "Message": err.get("message", "")}
            parsed["ResponseMetadata"] = _meta(status)
            return AWSResponse(None, status, {}, None), parsed
        if "from_document" in e:
            from .textract import build

            body = build(e, model.name, params)
        else:
            body = copy.deepcopy(e.get("response", {}))
        parsed = wire_response(e, model, body)
        parsed["ResponseMetadata"] = _meta(200)
        return AWSResponse(None, 200, {}, None), parsed

    def _keep(self, http_response: Any, parsed: dict, model: OperationModel, context: dict, **_: Any) -> None:
        params = to_json(model.input_shape, context.get("mockkit_params", {}))
        # a recording replays once per call, in order (like a VCR cassette), so page 1 cannot answer page 2
        entry: dict = {
            "service": model.service_model.service_name,
            "operation": model.name,
            "match": params,
            "times": 1,
        }
        body = {k: v for k, v in parsed.items() if k != "ResponseMetadata"}
        streaming = model.output_shape.serialization.get("payload") if model.has_streaming_output else None
        if "Error" in body:
            err = body.pop("Error")
            shape = model.service_model.shape_for_error_code(err.get("Code", ""))
            entry["error"] = {
                "code": err.get("Code"),
                "message": err.get("Message", ""),
                "status": http_response.status_code,
            }
            if body:
                entry["error"]["extra"] = to_json(shape, body)
        else:
            if streaming and isinstance(parsed.get(streaming), StreamingBody):
                data = parsed[streaming].read()
                parsed[streaming] = StreamingBody(io.BytesIO(data), len(data))
                body[streaming] = StreamingBody(io.BytesIO(data), len(data))
            entry["response"] = to_json(model.output_shape, body)
        self.recorded.append(entry)


ACCOUNT_ID = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")


def write_recording(path: Path, recorded: list[dict]) -> None:
    """Replace the `aws` section of a mock file with recorded calls (http and other keys are kept).
    Stable output (sorted keys, 2-space indent) so a re-record shows real changes in the diff; 12-digit
    account ids are replaced with 123456789012."""
    doc = json.loads(path.read_text()) if path.exists() else {}
    doc["aws"] = recorded
    text = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path.write_text(ACCOUNT_ID.sub("123456789012", text))
