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
import inspect
import io
import json
import re
import threading
import traceback
import warnings
import weakref
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import botocore.session
import jmespath
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.awsrequest import AWSResponse
from botocore.client import BaseClient
from botocore.exceptions import BotoCoreError, ClientError, DataNotFoundError, UnknownServiceError
from botocore.hooks import first_non_none_response
from botocore.model import OperationModel, ServiceModel, Shape
from botocore.regions import EndpointResolver
from botocore.response import StreamingBody
from botocore.utils import parse_timestamp

from . import access, aws_defaults, events, jobs, limits, paste, simulators, weather
from .calllog import CallLog
from .clock import Clock
from .limits import mode as limits_mode
from .memory import Memory, Unset, jsonable, refers
from .rds import DataApiTransactions
from .spec import Check, CheckError, MockError, available, matches, pairing, prepare, read_json, replaced, unused

_SER = TypeSerializer()
_DE = TypeDeserializer()
_SESSION = botocore.session.get_session()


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
    if isinstance(value, Check):  # with plain values the function gets a plain one too
        return value.reading(lambda v: _untyped(shape, v)) if plain else value
    if isinstance(value, dict) and set(value) == {"$exists"}:
        return value  # match operator at any level, handled by spec.matches
    if (
        isinstance(value, dict)
        and set(value) == {"$regex"}
        and plain
        and shape is not None
        and shape.name == "AttributeValue"
    ):
        return {"$either": [{"S": value}, {"N": value}]}  # a plain value may be text or a number
    if isinstance(value, dict) and set(value) in ({"$regex"}, {"$json"}):
        return {"S": value} if plain and shape is not None and shape.name == "AttributeValue" else value
    if isinstance(value, dict) and set(value) == {"$either"}:
        return value
    if isinstance(value, dict) and set(value) == {"$unordered"}:
        return _unordered_wire(shape, value["$unordered"], plain)
    if plain and shape is not None and shape.name == "AttributeValue":
        if isinstance(value, dict) and set(value) == {"$b64"}:
            decoded = _b64(value)
            return {"B": value if decoded is None else decoded}
        if isinstance(value, dict) and _has_operator(value):  # a map holding match operators: keep them working
            return {"M": {k: to_wire(shape, v, plain) for k, v in value.items()}}
        if isinstance(value, list) and _has_operator(value):
            return {"L": [to_wire(shape, v, plain) for v in value]}
        return _SER.serialize(_decimals(value))  # None -> {"NULL": true}
    if shape is None or value is None:
        return value
    t = shape.type_name
    if t == "structure" and isinstance(value, dict):
        out: dict = {}
        for k, v in value.items():
            m = shape.members.get(k)
            if k == streaming and m is not None:
                if isinstance(v, (bytes, bytearray)):
                    data = bytes(v)
                elif v is None:
                    out[k] = None
                    continue
                elif isinstance(v, dict) and set(v) == {"$b64"}:
                    decoded = _b64(v)
                    if decoded is None:
                        out[k] = v  # reported by the check that follows
                        continue
                    data = decoded
                else:
                    data = v.encode() if isinstance(v, str) else json.dumps(v).encode()
                out[k] = StreamingBody(io.BytesIO(data), len(data))
            else:
                out[k] = to_wire(m, v, plain)
        return out
    if t == "list" and isinstance(value, list):
        return [to_wire(shape.member, v, plain) for v in value]
    if t == "map" and isinstance(value, dict):
        return {k: to_wire(shape.value, v, plain) for k, v in value.items()}
    if t == "timestamp" and isinstance(value, bool):
        return str(value)  # botocore's validator would take True as epoch 1; a string makes it fail as it should
    if t == "timestamp" and isinstance(value, (str, int, float)):
        try:
            return parse_timestamp(value)
        except (ValueError, OverflowError, OSError):
            return value  # reported as a wrong type by the check that follows
    if t == "blob" and isinstance(value, str):
        try:
            return base64.b64decode(value, validate=True)
        except ValueError:
            return value  # reported by the check that follows
    if t == "blob" and isinstance(value, dict) and set(value) == {"$b64"}:
        decoded = _b64(value)
        return value if decoded is None else decoded
    if t == "blob" and isinstance(value, (dict, list)):  # JSON written inline, e.g. a Lambda Payload
        return json.dumps(value).encode()
    return value


_TYPES: dict[str, type | tuple[type, ...]] = {
    **dict.fromkeys(("S", "N"), str),
    **dict.fromkeys(("BOOL", "NULL"), bool),
    **dict.fromkeys(("L", "SS", "NS", "BS"), (list, tuple)),
    "B": (bytes, str),
    "M": dict,
}


def typed_value(entry: dict) -> Any:
    """The first DynamoDB value of a stub that is written in the typed form ({"S": "a"}), or None. Looked for where the
    service has such values, so an error's fields or a condition's names are not taken for one."""

    def first(shape: Shape | None, v: Any, inside: bool = False) -> Any:
        if shape is not None and shape.name == "AttributeValue":
            inside = True
        if inside:
            if isinstance(v, dict) and len(v) == 1:
                kind, x = next(iter(v.items()))
                if kind in _TYPES and isinstance(x, _TYPES[kind]):
                    return v
            below = [(None, x) for x in (v.values() if isinstance(v, dict) else v if isinstance(v, list) else ())]
        elif isinstance(v, dict):
            members = getattr(shape, "members", None)
            below = [
                (members.get(k) if members is not None else getattr(shape, "value", None), x) for k, x in v.items()
            ]
        else:
            below = [(getattr(shape, "member", None), x) for x in v] if isinstance(v, list) else []
        return next((found for s, x in below if (found := first(s, x, inside)) is not None), None)

    model = service_model(entry["service"]).operation_model(entry["operation"])
    found = first(model.input_shape, entry.get("match"))
    return found if found is not None else first(model.output_shape, entry.get("response"))


def _b64(value: dict) -> bytes | None:
    """The bytes of {"$b64": "..."}, or None when the text is not base64."""
    try:
        return base64.b64decode(value["$b64"], validate=True)
    except (ValueError, TypeError):
        return None


def _unordered_wire(shape: Shape | None, items: list, plain: bool) -> dict:
    """`$unordered` in typed form. Plain DynamoDB values: strings mean a string set (SS), numbers a number set
    (NS), since sets are the only DynamoDB values without an order; anything else is a list (L) in any order."""
    if plain and shape is not None and shape.name == "AttributeValue":
        # a Python list is stored as a list (L), a set as SS or NS: plain $unordered matches either
        # in a list a $regex item may meet a number ({"N": "10"}) or text ({"S": "ok"})
        as_list = {
            "L": {
                "$unordered": [
                    {"$either": [{"S": i}, {"N": i}]} if _regex(i) else to_wire(shape, i, plain) for i in items
                ]
            }
        }
        options = []
        if items and all(_number(i) or _regex(i) or isinstance(i, Check) for i in items):
            numbers = [
                str(_decimals(i)) if _number(i) else i.reading(Decimal) if isinstance(i, Check) else i for i in items
            ]
            options.append({"NS": {"$unordered": numbers}})
        if items and all(isinstance(i, (str, Check)) or _matcher(i) for i in items):
            options.append({"SS": {"$unordered": items}})
        if as_list not in options:
            options.append(as_list)
        return {"$either": options} if len(options) > 1 else options[0]
    member = getattr(shape, "member", None)
    return {"$unordered": [to_wire(member, i, plain) for i in items]}


def _matcher(v: Any) -> bool:
    return isinstance(v, dict) and len(v) == 1 and next(iter(v)) in ("$regex", "$json")


def _shown(item: Any) -> Any:
    """A stub item as the user wrote it: mockkit's own {"$either": [{"S": x}, {"N": x}]} becomes x."""
    if isinstance(item, dict) and set(item) == {"$either"}:
        inner = [next(iter(o.values())) for o in item["$either"] if isinstance(o, dict) and len(o) == 1]
        if inner and all(i == inner[0] for i in inner):
            return inner[0]
    return item


def _left_over(option: dict, actual: dict) -> int:
    kind, inner = next(iter(option.items()))
    want = inner.get("$unordered") if isinstance(inner, dict) else None
    if not isinstance(want, list) or not isinstance(actual.get(kind), list):
        return 0
    lone, extra = pairing(want, actual[kind])
    return len(lone) + len(extra)


def _regex(v: Any) -> bool:
    return isinstance(v, dict) and set(v) == {"$regex"}


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _has_operator(v: Any) -> bool:
    if isinstance(v, dict):
        return any(k.startswith("$") for k in v) or any(_has_operator(x) for x in v.values())
    return isinstance(v, Check) or (isinstance(v, list) and any(_has_operator(x) for x in v))


def to_json(shape: Shape | None, value: Any) -> Any:
    """Inverse of to_wire for recording: datetimes -> ISO, bytes -> base64, streams -> JSON or text."""
    if isinstance(value, StreamingBody):
        return stream_to_json(value.read())
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        doc = _exact_json(bytes(value))
        return doc if doc is not None else base64.b64encode(value).decode()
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


def _exact_json(data: bytes) -> Any:
    """Bytes as an inline JSON object/array only when writing it back gives the same bytes (sorted keys, default
    separators); otherwise None, and the caller keeps the exact bytes as text or base64."""
    try:
        doc = json.loads(data)
    except ValueError:
        return None
    if isinstance(doc, (dict, list)) and json.dumps(doc, sort_keys=True).encode() == data:
        return doc
    return None


def stream_to_json(data: bytes) -> Any:
    """Exact-round-trip JSON inline, other UTF-8 text as is, binary as {"$b64": ...} (round-trips via to_wire)."""
    doc = _exact_json(data)
    if doc is not None:
        return doc
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return {"$b64": base64.b64encode(data).decode()}


def snapshot(v: Any) -> Any:
    """Copy request params for matching; streams (open files, upload bodies) become "<stream>" instead of
    breaking deepcopy, and are left untouched for botocore."""
    if isinstance(v, dict):
        return {k: snapshot(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [snapshot(x) for x in v]
    if hasattr(v, "read"):  # read a seekable body for matching, then rewind it for botocore
        try:
            pos = v.tell()
            data = v.read()
            v.seek(pos)
            return data if isinstance(data, bytes) else str(data).encode()
        except (OSError, AttributeError, ValueError):
            return "<stream>"
    return copy.copy(v)


def mismatch(expected: Any, actual: Any, path: str = "match") -> str:
    """First place where a stub's `match` differs from the request."""
    if isinstance(expected, Check):
        return f"{path}: {expected!r}: {expected.refusal(actual)}"
    if isinstance(expected, dict) and set(expected) == {"$either"}:
        kind = next(iter(actual), None) if isinstance(actual, dict) and len(actual) == 1 else None
        same = [o for o in expected["$either"] if isinstance(o, dict) and kind in o]
        if same:  # of two lists (numbers or text), the one with the fewest items left over
            return mismatch(min(same, key=lambda o: _left_over(o, actual)), actual, path)
        kinds = ", ".join(dict.fromkeys(k for o in expected["$either"] for k in o))
        return f"{path}: stub wants one of {kinds}; request has {actual!r}"
    if isinstance(expected, dict) and set(expected) == {"$unordered"}:
        want = expected["$unordered"]
        if not isinstance(actual, list):
            return f"{path}: $unordered wants a list, request has {actual!r}"
        lone, extra = pairing(want, actual)
        parts = [f"no request item for {[_shown(want[i]) for i in lone]!r}"] if lone else []
        parts += [f"extra request items {[actual[j] for j in extra]!r}"] if extra else []
        return f"{path}: $unordered: " + "; ".join(parts or [f"stub has {len(want)} items, request {len(actual)}"])
    if isinstance(expected, dict) and set(expected) == {"$regex"}:
        return f"{path}: {actual!r} does not match $regex {expected['$regex']!r}"
    if isinstance(expected, dict) and set(expected) == {"$json"}:
        return mismatch(expected["$json"], read_json(actual), f"{path}.$json")
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path}: expected an object, request has {actual!r}"
        for k, v in expected.items():
            if isinstance(v, dict) and set(v) == {"$exists"}:
                if (k in actual) != bool(v["$exists"]):
                    return f"{path}.{k}: stub wants $exists={v['$exists']}"
                continue
            if k not in actual:
                return f"{path}.{k}: not in the request"
            if not matches(v, actual[k]):
                return mismatch(v, actual[k], f"{path}.{k}")
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        for i, (a, b) in enumerate(zip(expected, actual, strict=True)):
            if not matches(a, b):
                return mismatch(a, b, f"{path}[{i}]")
    return f"{path}: stub wants {_brief(expected)}, request has {_brief(actual)}"


def _brief(v: Any) -> str:
    """A long text, such as a file as base64, by its start and length."""
    return f"{v[:80]!r}... ({len(v)} characters)" if isinstance(v, str) and len(v) > 1000 else repr(v)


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
    "InvalidClientTokenId",
    "SignatureDoesNotMatch",
    "SlowDown",
    "PreconditionFailed",
}


@functools.cache
def _error_groups() -> list[dict]:
    """The status of codes the botocore models give none for, by page of the AWS documentation."""
    return list(json.loads((Path(__file__).parent / "data" / "error-status.json").read_text(encoding="utf-8")))


@functools.cache
def _statuses(group: str) -> dict[str, int]:
    """Code -> status for one `for` of the table: "any", "protocol:json", "service:s3"."""
    return {
        code: int(s)
        for g in _error_groups()
        if g["for"] == group
        for s, codes in g.get("status", {}).items()
        for code in codes
    }


@functools.cache
def _wire_codes(service: str) -> dict[str, str]:
    """Exception name -> the code AWS sends for it, where the botocore model leaves that out (SQS)."""
    return {k: v for g in _error_groups() if g["for"] == f"service:{service}" for k, v in g.get("wire", {}).items()}


def _error_shape(sm: ServiceModel, code: str) -> Any:
    """The modeled exception a stub means: by the code AWS sends, or by the exception's name."""
    names = {code} | {name for name, wire in _wire_codes(sm.service_name).items() if wire == code}
    return sm.shape_for_error_code(code) or next((s for s in sm.error_shapes if s.name in names), None)


def _wire_error(sm: ServiceModel, shape: Any, code: str) -> dict[str, str]:
    """`Error` as botocore's parser gives it: the code AWS sends, and for services that once spoke the Query protocol
    also the exception's name, from which botocore picks the class for SQS."""
    if shape is None:
        return {"Code": code}
    wire = shape.metadata.get("error", {}).get("code") or _wire_codes(sm.service_name).get(shape.name, shape.name)
    return {"Code": wire, **({"QueryErrorCode": shape.name} if "awsQueryCompatible" in sm.metadata else {})}


def _common_codes(sm: ServiceModel) -> set[str]:
    """Codes any operation of the service may answer: AWS's common errors, and the service's own table."""
    own = (f"protocol:{sm.metadata.get('protocol')}", f"service:{sm.service_name}")
    return {*GENERIC_ERRORS, *COMMON_STATUS, *(code for group in own for code in _statuses(group))}


def _codes(shapes: Any) -> set[str]:
    return {s.name for s in shapes} | {s.error_code for s in shapes if getattr(s, "error_code", None)}


def _known_codes(sm: ServiceModel) -> set[str]:
    """Codes a stub may use as they are: the model's names and codes, and the common ones."""
    return _codes(sm.error_shapes) | GENERIC_ERRORS | {*COMMON_STATUS, *_wire_codes(sm.service_name).values()}


def _other_region(e: dict) -> str | None:
    """A note for a `region` that a global service is not signed for. No error: a client with its own `endpoint_url`
    signs for the Region it was made with."""
    here = signing_region(e["service"], e["region"]) if "region" in e else None
    if here == e.get("region"):
        return None
    return (
        f"{e['_src']}: {e['service']} is a global service: its calls count as {here}, so `region` {e['region']} "
        "matches only a client with its own endpoint_url"
    )


def undeclared_code(e: dict) -> str | None:
    """A note for an error stub whose code belongs to the service but not to the operation: AWS would not answer it
    there. A note and no error, because the models are not complete."""
    if "error" not in e or e["error"].get("unmodeled"):
        return None
    sm = service_model(e["service"])
    code, declared = str(e["error"].get("code")), _codes(sm.operation_model(e["operation"]).error_shapes)
    if (
        code in declared
        or getattr(_error_shape(sm, code), "name", None) in declared
        or code in _common_codes(sm)
        or re.fullmatch(r"[3-5][0-9][0-9]", code)
    ):
        return None
    return (
        f"{e['_src']}: {e['service']}.{e['operation']} does not declare {code} in the botocore model "
        f'(it declares: {", ".join(sorted(declared)) or "none"}); `"unmodeled": true` in the error says it is real'
    )


@functools.cache
def service_model(name: str) -> ServiceModel:
    try:
        return _SESSION.get_service_model(name)
    except UnknownServiceError:
        close = difflib.get_close_matches(name, _SESSION.get_available_services(), n=3)
        raise MockError(f"unknown AWS service {name!r}" + (f"; did you mean {close}?" if close else "")) from None


_NUMBER = {"integer": (int,), "long": (int,), "float": (float, Decimal, int), "double": (float, Decimal, int)}


@functools.cache
def signing_region(service: str, region: str) -> str:
    """The Region botocore's endpoint data signs a service's requests for: the client's own, but for a global service
    (IAM, Route 53; the client says `aws-global`) one of the partition, us-east-1 in `aws`."""
    endpoint = EndpointResolver(_SESSION.get_data("endpoints")).construct_endpoint(service, region) or {}
    if str(endpoint.get("endpointName", "")).endswith("-global") and "credentialScope" in endpoint:
        return str(endpoint["credentialScope"]["region"])
    for partition in _SESSION.get_data("partitions")["partitions"]:
        if region == f"{partition['id']}-global":
            return str(partition["outputs"]["implicitGlobalRegion"])
    return region


def _call_region(service: str, context: dict, client: Any) -> str:
    """The Region this call is signed for. The endpoint rules of the service decide (Billing: us-east-1 from anywhere);
    botocore has just asked them. Where they name none (a custom `endpoint_url`), the client's signer knows."""
    region = str((context.get("signing") or {}).get("region") or "*")
    if "*" in region:  # none, or a signature for every Region
        signer = getattr(client, "_request_signer", None)
        region = str(getattr(signer, "region_name", None) or context.get("client_region") or "us-east-1")
    return signing_region(service, region) if region.endswith("-global") else region


ENUM_HINT = ' (a service may add values the model lacks: `"open_enums": true` in the stub lets one through)'


def _filled_in_later(value: str) -> bool:
    """One of mockkit's own placeholders: its value is not known when the file loads."""
    return value in ("{mysql_host}", "{mysql_port}") or refers(value)


def answer_problems(value: Any, shape: Shape, path: str = "response") -> list[str]:
    """What is wrong with an answer: a wrong type or a field the service does not have. Nothing else.
    botocore's own validator is written for requests: it also wants every required field and checks lengths and
    ranges. Answers and requests share shapes, so real answers break those rules (Kinesis PutRecords answers
    FailedRecordCount 0 where the model says min 1), and a test needs only the fields its code reads."""
    t = shape.type_name

    def wrong(valid: str) -> list[str]:
        return [f"Invalid type for parameter {path}, value: {value!r}, type: {type(value)}, valid types: {valid}"]

    if t == "structure":
        if getattr(shape, "is_document_type", False):
            try:
                json.dumps(value, allow_nan=False)  # NaN and Infinity are not JSON
            except (TypeError, ValueError):
                return wrong("JSON")
            return []
        if not isinstance(value, dict):
            return wrong("<class 'dict'>")
        out = []
        if getattr(shape, "is_tagged_union", False) and len(value) > 1:
            out.append(f"{path}: takes one key out of {sorted(shape.members)}, got {sorted(value)}")
        for k, v in value.items():
            if k not in shape.members:
                out.append(f'Unknown parameter in {path}: "{k}", must be one of: {", ".join(shape.members)}')
            else:
                out += answer_problems(v, shape.members[k], f"{path}.{k}")
        return out
    if t == "list":
        if not isinstance(value, (list, tuple)):
            return wrong("<class 'list'>, <class 'tuple'>")
        return [x for i, v in enumerate(value) for x in answer_problems(v, shape.member, f"{path}[{i}]")]
    if t == "map":
        if not isinstance(value, dict):
            return wrong("<class 'dict'>")
        out = [
            f"Invalid type for parameter {path} (key: {k!r}), valid types: <class 'str'>"
            for k in value
            if not isinstance(k, str)
        ]
        out += [x for k in value if isinstance(k, str) for x in answer_problems(k, shape.key, f"{path} (key)")]
        return out + [x for k, v in value.items() for x in answer_problems(v, shape.value, f"{path}.{k}")]
    if t == "string":
        if not isinstance(value, str):
            return wrong("<class 'str'>")
        allowed = getattr(shape, "enum", None)
        if allowed and value not in allowed and not _filled_in_later(value):
            return [f"{path}: {value!r} is not one of {list(allowed)}{ENUM_HINT}"]
        return []
    if t in _NUMBER:
        ok = isinstance(value, _NUMBER[t]) and not isinstance(value, bool)
        ok = ok or value in ("{mysql_port}", "{mysql_reader_port}")  # filled in when the test starts
        return [] if ok else wrong(", ".join(str(x) for x in _NUMBER[t]))
    if t == "boolean":
        return [] if isinstance(value, bool) else wrong("<class 'bool'>")
    if t == "timestamp":
        if isinstance(value, datetime):
            return []
        try:
            if isinstance(value, bool):
                raise ValueError
            parse_timestamp(value)
        except (ValueError, TypeError, OverflowError, OSError):  # OSError: Windows, a number out of range
            return wrong("<class 'datetime.datetime'>, timestamp-string")
        return []
    if t == "blob":
        if isinstance(value, str) or (isinstance(value, dict) and set(value) == {"$b64"}):  # not decoded by to_wire
            return [f"Invalid value for parameter {path}: write bytes as base64 text; {value!r} is not base64"]
        ok = isinstance(value, (bytes, bytearray)) or hasattr(value, "read")
        return [] if ok else wrong("base64 text, inline JSON")
    return []


def missing_members(value: Any, shape: Shape, path: str = "response") -> list[str]:
    """Paths of the output members the botocore model calls required and an answer leaves out. Only for stubs that
    ask for it (`complete`): a test needs only the fields its code reads."""
    t = shape.type_name
    if t == "structure" and isinstance(value, dict):
        out = [f"{path}.{name}" for name in shape.required_members if name not in value]
        members = shape.members
        return out + [
            x for k, v in value.items() if k in members for x in missing_members(v, members[k], f"{path}.{k}")
        ]
    if t == "list" and isinstance(value, list):
        return [x for i, v in enumerate(value) for x in missing_members(v, shape.member, f"{path}[{i}]")]
    if t == "map" and isinstance(value, dict):
        return [x for k, v in value.items() for x in missing_members(v, shape.value, f"{path}.{k}")]
    return []


class StubEventStream:
    """What the code gets for an event-stream field (Bedrock ConverseStream `stream`, S3 Select `Payload`).
    As botocore's EventStream: read once, nothing after `close()`, and an event whose shape is an exception
    raises EventStreamError when it is reached."""

    def __init__(self, events: list, shape: Shape, operation: str):
        self._left = iter(events)
        self._shape, self._operation = shape, operation

    def _next(self) -> Any:
        from botocore.exceptions import EventStreamError

        event = next(self._left)  # StopIteration ends the stream
        ((name, body),) = event.items()
        if self._shape.members[name].metadata.get("exception"):
            self._left = iter(())
            text = body.get("message", body.get("Message", "")) if isinstance(body, dict) else ""
            raise EventStreamError({"Error": {"Code": name, "Message": str(text)}}, self._operation)
        return event

    def __iter__(self) -> Iterator[dict]:
        while True:
            try:
                yield self._next()
            except StopIteration:
                return

    def get_initial_response(self) -> Any:
        from botocore.eventstream import NoInitialResponseError

        raise NoInitialResponseError()

    def close(self) -> None:
        self._left = iter(())


class AsyncStubEventStream(StubEventStream):
    """For aiobotocore clients: `async for`; a plain `for` is refused, as aiobotocore's stream does."""

    def __iter__(self) -> Iterator[dict]:
        raise NotImplementedError("Use async-for instead")

    def __aiter__(self) -> Any:
        return self

    async def __anext__(self) -> dict:
        try:
            event: dict = self._next()
        except StopIteration:
            raise StopAsyncIteration from None
        return event

    async def get_initial_response(self) -> Any:
        return StubEventStream.get_initial_response(self)


class _Received:
    """The received answer that aiobotocore's own body class reads from, as aiohttp gives it."""

    url = "mockkit"

    def __init__(self, data: bytes):
        self.content, self._file, self._size = self, io.BytesIO(data), len(data)

    async def read(self, n: int = -1) -> bytes:
        return self._file.read(n)

    def at_eof(self) -> bool:
        return self._file.tell() == self._size

    def close(self) -> None:
        self._file = io.BytesIO()


def _body(data: bytes, is_async: bool) -> Any:
    """A streaming body (S3 `Body`, Lambda `Payload`) of the class the client's library gives."""
    if not is_async:
        return StreamingBody(io.BytesIO(data), len(data))
    from aiobotocore.response import StreamingBody as AsyncStreamingBody

    return AsyncStreamingBody(_Received(data), len(data))


def _stream_member(model: OperationModel) -> str | None:
    if model.output_shape is None:
        return None
    return next((k for k, m in model.output_shape.members.items() if m.serialization.get("eventstream")), None)


# AWS always sends these, and boto3 reads them without a default (Table.batch_writer). Empty is the true answer
# of a stub that names no left-over work; nothing else is ever added to an answer.
_ALWAYS_SENT: dict[tuple[str, str], dict[str, Any]] = {
    ("dynamodb", "BatchWriteItem"): {"UnprocessedItems": {}},
    ("dynamodb", "BatchGetItem"): {"Responses": {}, "UnprocessedKeys": {}},
}


def wire_response(e: dict, model: OperationModel, body: dict, is_async: bool = False) -> dict:
    """Stub JSON -> parsed response, checked against the botocore output shape (types and field names).
    `body` is not changed."""
    where = f"{model.service_model.service_name}.{model.name}"
    if model.output_shape is None:
        if body not in ({}, None) or isinstance(body, bool):
            raise MockError(f"{e['_src']}: {model.name} returns no body; remove `response`")
        return {}
    plain = bool(e.get("plain"))
    stream_name = _stream_member(model)
    stream = None
    missing: list[str] = []
    if stream_name is not None and isinstance(body, dict) and stream_name in body:
        es = model.output_shape.members[stream_name]
        events = body[stream_name]
        body = {k: v for k, v in body.items() if k != stream_name}
        if not isinstance(events, list) or not all(isinstance(x, dict) and len(x) == 1 for x in events):
            raise MockError(
                f"{e['_src']}: `{stream_name}` of {where} is an event stream: write a list of events, each an "
                f"object with one key out of {sorted(es.members)}"
            )
        wired = [to_wire(es, ev, plain) for ev in events]
        bad = [x for i, w in enumerate(wired) for x in answer_problems(w, es, f"response.{stream_name}[{i}]")]
        if e.get("open_enums"):
            bad = [b for b in bad if not b.endswith(ENUM_HINT)]
        if bad:
            raise MockError(f"{e['_src']}: response does not fit the botocore shape of {where}:\n" + "\n".join(bad))
        missing = [x for i, w in enumerate(wired) for x in missing_members(w, es, f"response.{stream_name}[{i}]")]
        stream = (AsyncStubEventStream if is_async else StubEventStream)(wired, es, model.name)
    streaming = model.output_shape.serialization.get("payload") if model.has_streaming_output else None
    parsed = to_wire(model.output_shape, body, plain, streaming)
    bad = answer_problems(parsed, model.output_shape)
    if e.get("open_enums"):
        bad = [b for b in bad if not b.endswith(ENUM_HINT)]
    if bad:
        raise MockError(f"{e['_src']}: response does not fit the botocore shape of {where}:\n" + "\n".join(bad))
    parsed = dict(parsed)
    for k, v in _ALWAYS_SENT.get((model.service_model.service_name, model.name), {}).items():
        parsed.setdefault(k, copy.deepcopy(v))
    if stream is not None:
        parsed[stream_name] = stream
    if is_async and streaming is not None and isinstance(parsed.get(streaming), StreamingBody):
        parsed[streaming] = _body(parsed[streaming].read(), is_async)
    if e.get("_complete"):
        missing = missing_members(parsed, model.output_shape) + missing
        if missing:
            raise MockError(
                f"{e['_src']}: the answer of {where} leaves out what the botocore model calls required: "
                f'{", ".join(missing)}. Add them, or say that the answer is short on purpose: `"partial": true`'
            )
    return parsed


def _several(v: Any) -> list:
    return v if isinstance(v, list) else [v]


@functools.cache
def _paginator(service: str, operation: str) -> dict | None:
    """botocore's own description of the operation's pages. An operation it has no paginator for (Textract
    GetDocumentAnalysis) has pages when both the request and the answer have a `NextToken`; None: it has none."""
    try:
        return dict(_SESSION.get_paginator_model(service).get_paginator(operation))
    except (DataNotFoundError, ValueError):
        model = service_model(service).operation_model(operation)
        shapes = (model.input_shape, model.output_shape)
        paged = all(shape is not None and "NextToken" in shape.members for shape in shapes)
        return {"input_token": "NextToken", "output_token": "NextToken"} if paged else None


def next_tokens(pager: dict, answer: dict) -> dict[str, Any]:
    """Request parameter -> token for the page after `answer`; empty on the last page. Read as botocore's paginator
    does: nothing while `more_results` (IsTruncated) is false, and an empty token is no token."""
    if "more_results" in pager and not jmespath.search(pager["more_results"], answer):
        return {}
    pairs = zip(_several(pager["output_token"]), _several(pager["input_token"]), strict=True)
    return {name: token for path, name in pairs if (token := jmespath.search(path, answer))}


class _Listing:
    """The pages of one listing (`strict_pages` stubs in a row). `given`: page number -> the tokens its answer held;
    `dropped`: the page whose token no request has sent yet."""

    def __init__(self, pager: dict):
        self.names = _several(pager["input_token"])
        self.given: dict[int, dict] = {}
        self.dropped: int | None = None

    def answered(self, page: int, tokens: dict) -> None:
        self.given[page] = tokens
        self.dropped = page if tokens else None

    def refuses(self, page: int, params: dict, own_token: bool) -> str | None:
        """Why this page does not answer the request; None when it does. `own_token`: the stub's match names one."""
        sent = {n: params[n] for n in self.names if n in params}
        said = f"sends {sent}" if sent else f"sends no {' / '.join(self.names)}"
        if page == 1:
            if not sent and self.dropped is not None:
                return f"page {self.dropped} returned a token this request does not send: {self.given[self.dropped]}"
            return f"page 1 is answered without a token; the request {said}" if sent and not own_token else None
        if page - 1 not in self.given:
            return f"page {page} is answered after page {page - 1}"
        want = self.given[page - 1]
        if want in (sent, _without_accounts(sent)):
            return None
        return f"page {page} is answered only for the token page {page - 1} returned: {want}; the request {said}"


def check_entry(e: dict) -> None:
    """At load time: service, operation, match keys, error code and response shape must exist in the model."""
    sm = service_model(e["service"])
    if e["operation"] not in sm.operation_names:
        close = difflib.get_close_matches(e["operation"], sm.operation_names, n=3)
        raise MockError(f"{e['_src']}: {e['service']} has no operation {e['operation']!r}; did you mean {close}?")
    model = sm.operation_model(e["operation"])
    if not isinstance(e.get("match", {}), dict):
        raise MockError(f"{e['_src']}: `match` must be an object")
    members = set(model.input_shape.members) if model.input_shape else set()
    bad = set(e.get("match", {})) - members
    if bad:
        raise MockError(f"{e['_src']}: match key(s) {sorted(bad)} are not parameters of {model.name}")
    kind = e.get("match", {}).get("InvocationType")
    if (e["service"], e["operation"]) == ("lambda", "Invoke") and isinstance(kind, str) and kind in LAMBDA_NO_REPLY:
        payload = e["response"].get("Payload") if isinstance(e.get("response"), dict) else None
        if payload not in (None, "", {"$b64": ""}):
            raise MockError(
                f"{e['_src']}: an Invoke with InvocationType {kind} answers with an empty payload, the function's "
                f"answer never comes back; remove `Payload` from the response"
            )
    kinds = [k for k in ("response", "error", "from_document") if k in e]
    if len(kinds) > 1:
        raise MockError(f"{e['_src']}: use one of response / error / from_document, not {kinds}")
    if "error" in e:
        if not isinstance(e["error"], dict) or set(e["error"]) - {"code", "message", "status", "extra", "unmodeled"}:
            raise MockError(f"{e['_src']}: `error` takes code, message, status, extra, unmodeled")
        if int(e["error"].get("status", 400)) < 300:
            raise MockError(f"{e['_src']}: error status must be >= 300 (botocore raises only for those)")
        known = _known_codes(sm)
        code = str(e["error"].get("code"))
        # S3 HEAD errors carry the status as the code ("404"); recordings mark codes the model lacks as unmodeled
        if code not in known and not re.fullmatch(r"[3-5][0-9][0-9]", code) and not e["error"].get("unmodeled"):
            if code in _statuses(f"service:{sm.service_name}"):
                raise MockError(
                    f"{e['_src']}: error code {code!r} is not an error of {e['service']} in the botocore model, but "
                    f'AWS documents it: add `"unmodeled": true` to the error'
                )
            close = difflib.get_close_matches(str(e["error"].get("code")), sorted(known), n=3)
            raise MockError(
                f"{e['_src']}: error code {e['error'].get('code')!r} is not an error of {e['service']}; "
                f"did you mean {close}?"
            )
    elif "from_document" not in e and "_answer" not in e and not refers(e.get("response")):
        # a function's answer, or one with `${name}`, is checked when it is given
        wire_response(e, model, copy.deepcopy(e.get("response", {})))
    jobs.check(e, model)


LAMBDA_NO_REPLY = {"Event": 202, "DryRun": 204}
COMMON_STATUS = _statuses("any")


def _default_status(sm: ServiceModel, shape: Any, code: str) -> int:
    """The status of an error stub that names none. The SDK decides on retries from this number. In this order: a code
    that is a status (S3 HEAD answers), the modeled exception's own, 500 for one the model marks as the service's fault
    (https://smithy.io/2.0/spec/http-bindings.html#default-http-status-codes), the documented tables, else 400."""
    if re.fullmatch(r"[3-5][0-9][0-9]", code):
        return int(code)
    if shape is not None:
        status = shape.metadata.get("error", {}).get("httpStatusCode")
        if status:
            return int(status)
        if _SESSION.get_service_data(sm.service_name)["shapes"][shape.name].get("fault"):
            return 500
    for group in (f"service:{sm.service_name}", f"protocol:{sm.metadata.get('protocol')}"):
        if code in _statuses(group):
            return _statuses(group)[code]
    return COMMON_STATUS.get(code, 400)


def _json_blobs_parsed(shape: Shape | None, request: Any) -> Any:
    """A blob member that holds a JSON object or array (a Lambda Payload) is matched as JSON, whatever its spaces and
    key order and whether the code sent bytes, text or a file."""
    members = getattr(shape, "members", None)
    if not isinstance(request, dict) or not members:
        return request
    for name, member in members.items():
        value = request.get(name)
        if member.type_name == "blob" and isinstance(value, str):
            try:
                try:
                    doc = json.loads(base64.b64decode(value, validate=True))
                except ValueError:
                    doc = json.loads(value)  # text sent as it is
            except ValueError:
                continue
            if isinstance(doc, (dict, list)):
                request[name] = doc
    return request


def _meta(status: int) -> dict:
    return {"RequestId": "mockkit", "HTTPStatusCode": status, "HTTPHeaders": {}, "RetryAttempts": 0}


_ACTIVE: list[AwsMock] = []  # innermost last
SETUP = threading.local()  # .on: this thread prepares moto; its calls skip stubs, call lists and messages
_STATE: dict[str, Any] = {"patch": None, "clients": weakref.WeakSet(), "lock": threading.RLock()}


def _async_patchers() -> list[Any]:
    """aiobotocore (and aioboto3 on top of it) overrides _make_api_call with an async version that emits the same
    events, so the same handlers work once its clients are attached too."""
    try:
        from aiobotocore.client import AioBaseClient
    except ImportError:
        return []
    original = AioBaseClient._make_api_call

    async def wrapper(client: Any, operation_name: str, api_params: dict) -> Any:
        _attach(client)
        return await original(client, operation_name, api_params)

    return [mock.patch.object(AioBaseClient, "_make_api_call", wrapper)]


def _token_patcher() -> Any:
    """A token of `generate_db_auth_token` is dated by the test's clock: botocore signs it without a call, with the real
    time, so after `clock.advance()` a new token would look as old as one the code kept. The signature is not made
    again (mockkit checks its form only). aiobotocore has a signer of its own, which is left alone."""
    from botocore.signers import RequestSigner

    original = RequestSigner.generate_presigned_url

    def presign(self: Any, *args: Any, **kwargs: Any) -> str:
        url = str(original(self, *args, **kwargs))
        clock = _ACTIVE[-1].clock if _ACTIVE else Clock()
        moved = 0.0 if clock.is_frozen else clock.elapsed()  # in frozen() botocore sees the clock itself
        if kwargs.get("signing_name") != "rds-db" or not moved:
            return url

        def later(_: re.Match) -> str:
            # from now, not from the date it has: a server that checks signatures moves that one already (http.py)
            made = datetime.now(timezone.utc) + timedelta(seconds=moved)
            return f"X-Amz-Date={made:%Y%m%dT%H%M%SZ}"

        return re.sub(r"X-Amz-Date=(\w+)", later, url)

    return mock.patch.object(RequestSigner, "generate_presigned_url", presign)


def _waiter_config(kwargs: dict, waiter: Any = None) -> dict:
    """A waiter sleeps between tries (20 s for a DynamoDB table). A stubbed answer does not need the time: the
    delay is 0 while a mock is active. A mock that records talks to real AWS, so then the delay stays. The delay
    the caller gave is still checked, so a mistake there fails as it would without mockkit. A service left to another
    tool keeps its delay."""
    with _STATE["lock"]:
        active = list(_ACTIVE)
    if not active or any(m.record for m in active):
        return kwargs
    method = getattr(getattr(waiter, "_operation_method", None), "_client_method", None)
    client = getattr(method, "__self__", None)
    if client is not None and any(client.meta.service_model.service_name in m.leave for m in active):
        return kwargs
    config = kwargs.get("WaiterConfig", {})
    if not isinstance(config, dict):
        return kwargs  # botocore fails on it, as without mockkit
    given = config.get("Delay", 0)
    if isinstance(given, bool) or not isinstance(given, (int, float)):
        raise TypeError(f"WaiterConfig Delay must be a number of seconds, got {given!r}")
    if not given >= 0 or given == float("inf"):  # also NaN
        raise ValueError(f"WaiterConfig Delay must be a number of seconds, 0 or more; got {given!r}")
    return {**kwargs, "WaiterConfig": {**config, "Delay": 0}}


def _waiter_patchers() -> list[Any]:
    from botocore.waiter import Waiter

    original = Waiter.wait

    def wait(self: Any, **kwargs: Any) -> Any:
        return original(self, **_waiter_config(kwargs, self))

    patchers = [mock.patch.object(Waiter, "wait", wait)]
    try:
        from aiobotocore.waiter import AIOWaiter
    except ImportError:
        return patchers
    original_async = AIOWaiter.wait

    async def wait_async(self: Any, **kwargs: Any) -> Any:
        return await original_async(self, **_waiter_config(kwargs, self))

    return [*patchers, mock.patch.object(AIOWaiter, "wait", wait_async)]


def _is_async(client: Any) -> bool:
    try:
        from aiobotocore.client import AioBaseClient
    except ImportError:
        return False
    return isinstance(client, AioBaseClient)


def _attach(client: BaseClient) -> None:
    with _STATE["lock"]:
        if client in _STATE["clients"]:
            return
        ev = client.meta.events
        # same node as boto3's DynamoDB resource transforms ("before-parameter-build.dynamodb"), registered last,
        # so the stash sees the typed request botocore will send
        sid = client.meta.service_model.service_id.hyphenize()
        ev.register_last(f"before-parameter-build.{sid}", _stash, unique_id="mockkit-p")
        ev.register_first("before-call.*.*", functools.partial(_respond, client=client), unique_id="mockkit-c")
        ev.register_last("after-call.*.*", _keep, unique_id="mockkit-r")
        _STATE["clients"].add(client)


def _stash(params: dict, context: dict, model: OperationModel | None = None, **_: Any) -> None:
    # handlers stay attached after a mock ends; they do nothing then
    if _ACTIVE and not (model is not None and _left(model)):
        context["mockkit_params"] = snapshot(params)
        if model is not None:
            _for_moto(params, model)
            weather.prepare(params, context, model)


def _left(model: OperationModel) -> bool:
    """Is this service left to another tool (`leave`)? Its handler for `before-call` runs after mockkit's own."""
    service = model.service_model.service_name
    with _STATE["lock"]:
        return any(service in m.leave for m in _ACTIVE)


def _for_moto(params: dict, model: OperationModel) -> None:
    """MaxKeys=5000 is no error on AWS, the page just holds 1,000 keys. moto would return all of them, so it gets the
    number AWS uses, and an entry AWS refuses in a form it refuses too; the call list keeps what the code sent."""
    service = model.service_model.service_name
    with _STATE["lock"]:
        active = list(_ACTIVE)
    switch = limits.in_force(active)
    if not switch or any(m.record for m in active) or not any(service in m.moto for m in active):
        return
    for name, most in limits.caps(service, model.name).items():
        if isinstance(params.get(name), int) and params[name] > most:
            params[name] = most
    if switch is True and not getattr(SETUP, "on", False):
        limits.for_moto(service, model.name, params)


def _respond(model: OperationModel, params: dict, context: dict, client: BaseClient | None = None, **_: Any) -> Any:
    """One handler for all active mocks: the innermost mock that has a matching stub answers.
    A stubbed error then goes through botocore's own retry decision (the `needs-retry` event its retry modes
    listen to), so a throttle followed by a success behaves as it does against AWS; the backoff sleep is skipped, and
    its length is kept in the call log."""
    with _STATE["lock"]:
        active = list(_ACTIVE)
    if not active or _left(model):
        return None
    if getattr(SETUP, "on", False):
        service = model.service_model.service_name
        for m in reversed(active):
            if simulators.of(m.simulators, service):
                return simulators.answer(m, service, model, params, context)
        if client is not None and any(service in m.moto for m in active):
            from . import moto_backend

            moto_backend.attach(client)
        return None
    context["mockkit_request"] = params
    again = functools.partial(_respond, model, params, context, client)
    refused = weather.throttle(model, params, context, client, again)
    if refused is not None:
        return refused
    # compare in JSON form (bytes -> JSON or base64, datetimes -> ISO), the form mock files and recordings use
    request = _json_blobs_parsed(model.input_shape, to_json(model.input_shape, context.get("mockkit_params", {})))
    attempts, waited = 1, 0.0
    while True:
        response = _answer(active, model, request, context, client, attempts, waited)
        if response is None:  # an outer record-mode mock takes the call, or moto
            return None
        if response[0].status_code < 300 or client is None:
            return _attempted(response, attempts)
        emitted = ask_retry(client, model, response, attempts, params)
        if inspect.isawaitable(emitted):  # aiobotocore: its retry handlers are async, so the loop goes on in one
            again = functools.partial(_answer, active, model, request, context, client)
            return _respond_async(emitted, response, again, client, model, params)
        retry = first_non_none_response(emitted)
        if retry is None or retry is False:
            return _attempted(response, attempts)
        attempts += 1
        waited += float(retry)  # what botocore's endpoint would give to time.sleep


def ask_retry(client: Any, model: OperationModel, response: Any, attempts: int, params: dict) -> Any:
    """botocore's own decision about this answer (awaitable for an async client)."""
    return client.meta.events.emit(
        f"needs-retry.{model.service_model.service_id.hyphenize()}.{model.name}",
        response=response,
        endpoint=getattr(client, "_endpoint", None),
        operation=model,
        attempts=attempts,
        caught_exception=None,
        request_dict=params,
    )


async def _respond_async(
    emitted: Any, response: Any, again: Any, client: Any, model: OperationModel, params: dict
) -> Any:
    """The rest of `_respond` for an aiobotocore client, which awaits what its before-call handlers return."""
    attempts, waited = 1, 0.0
    while True:
        retry = first_non_none_response(await emitted)
        if retry is None or retry is False:  # not `not retry`: 0 means again, without a wait
            return _attempted(response, attempts)
        attempts += 1
        waited += float(retry)
        response = again(attempts, waited)
        if response is None:
            return None
        if response[0].status_code < 300:
            return _attempted(response, attempts)
        emitted = ask_retry(client, model, response, attempts, params)


def _attempted(response: Any, attempts: int) -> Any:
    """`ResponseMetadata.RetryAttempts` as botocore reports it: the tries before this answer."""
    meta = response[1].get("ResponseMetadata") if isinstance(response[1], dict) else None
    if isinstance(meta, dict):
        meta["RetryAttempts"] = attempts - 1
    return response


def _answer(
    active: list[AwsMock],
    model: OperationModel,
    request: dict,
    context: dict,
    client: BaseClient | None = None,
    attempt: int = 1,
    waited: float = 0.0,
) -> Any:
    service, op = model.service_model.service_name, model.name
    call = {"service": service, "operation": op, "params": request}
    count = 0
    for m in active:
        with m._lock:
            m.calls.append(call)
            if m is active[-1]:
                count = len(m.calls)  # this call's own number, read with the append
    for m in active:  # busy before the call is logged: the end-of-test wait never sees one without the other
        with m._lock:
            m.busy += 1
    logged: list = []
    try:
        target = f"{service}.{op}"
        logged = [(m.log, m.log.add("aws", target, request, attempt, waited)) for m in active if m.log is not None]
        context["mockkit_calls"] = [c for _, c in logged]
        if count > active[-1].max_calls:
            text = (
                f"more than {active[-1].max_calls} AWS calls in one test: a pagination or retry loop "
                f"that never ends? (raise AwsMock.max_calls if this is intended)"
            )
            _keep_error(active, f"{service}.{op}", "too many", text)
            raise MockError(text)
        return _answer_one(active, model, request, context, client, logged)
    finally:
        for log, c in logged:  # no stub, an error, or recording: the call is settled all the same
            if not c.done:
                log.answered(c, c.stub)
        for m in active:
            with m._lock:
                m.busy -= 1


def _keep_error(active: list[AwsMock], target: str, kind: str, text: str) -> None:
    """Kept for the end of the test: another thread, or code that catches every error, hides it."""
    for m in active:
        with m._lock:
            m.errors.append(((threading.get_ident(), threading.current_thread().name), target, kind, text))


def _answer_one(
    active: list[AwsMock], model: OperationModel, request: dict, context: dict, client: BaseClient | None, logged: list
) -> Any:
    service, op = model.service_model.service_name, model.name
    near: list[str] = []
    failed: list[dict] = []  # batch entries AWS refuses one by one, in the answer of a call that succeeds
    region = _call_region(service, context, client)
    if not any(m.record for m in active):  # permissions first: AWS's answer to a caller who may not do it at all
        on_moto = any(service in m.moto for m in active)
        spared = tuple(m.access for m in active if m.access.spares(m.weather.is_the_tests_own))
        denied = access.check(
            [m.access for m in active], service, op, context.get("mockkit_params", {}), region, client, on_moto, spared
        )
        if denied:
            return _denied(active, denied, model, request, client, logged)
    if not any(m.record for m in active) and limits.in_force(active):
        # before any stub or moto: AWS refuses these whatever else is true. The typed request: bytes count as bytes
        sent, on_moto = context.get("mockkit_params", {}), any(service in m.moto for m in active)
        over = limits.check(service, op, sent, _own_limit if on_moto else None)
        failed = limits.failed_entries(service, op, sent)
        if limits.in_force(active) == "warn":
            notes = ([over["hint"]] if over else []) + [f"entry {f['Id']}: {f['Message']}" for f in failed]
            for note in notes:
                warnings.warn(f"{service}.{op}: {note}", stacklevel=2)
            over, failed = None, []
        if over:
            for log, c in logged:
                log.answered(c, "limits")
            for m in active:
                m.refused.append(f"{service}.{op} got {over['code']} from mockkit: {over['hint']}")
            refusal = {
                "service": service,
                "operation": op,
                "_src": "limits",
                "error": {k: over[k] for k in ("code", "message", "status")},
            }
            response, parsed = active[-1]._build(refusal, model, request, _is_async(client))
            # AWS's text stays AWS's text: code may compare it. Why mockkit says so is here and in the test report
            parsed["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-limit"] = over["hint"]
            return response, parsed
        lost = active[0].transactions.refuse(service, op, request, [e for m in active for e in m.entries])
        if lost:
            for log, c in logged:
                log.answered(c, "transactions")
            refusal = {"service": service, "operation": op, "_src": "transactions", "error": lost}
            return active[-1]._build(refusal, model, request, _is_async(client))
    request, ready = weather.debts(model, request, context)
    if ready is not None:
        for log, c in logged:
            log.answered(c, "weather")
        return ready
    for m in reversed(active):
        if m.record:
            context["mockkit_record"] = m
            return None
        try:
            hit = m._find(model, request, near, region)
        except CheckError as e:  # like the bug of an answer function
            _keep_error(active, f"{service}.{op}", "answer", str(e))
            raise
        if hit is not None:
            for log, c in logged:
                log.answered(c, hit.get("name", hit["_src"]))
            try:
                answer = m._build(hit, model, request, _is_async(client))
            except ClientError as e:  # an answer function's: of the class that `except client.exceptions.X` catches
                code = str(e.response.get("Error", {}).get("Code", ""))
                if type(e) is not ClientError or client is None:
                    raise
                raise client.exceptions.from_code(code)(e.response, op) from None
            if failed and "Error" not in answer[1]:
                limits.fail_entries(service, answer[1], failed)
            active[0].transactions.follow(service, op, request, answer[0].status_code, answer[1])
            return answer
    for m in reversed(active):
        if simulators.of(m.simulators, service):
            for log, c in logged:
                log.answered(c, "simulator")
            http, parsed = simulators.answer(m, service, model, context["mockkit_request"], context)
            if _is_async(client) and hasattr(parsed.get("Body"), "read"):
                parsed["Body"] = _body(parsed["Body"].read(), True)
            return http, parsed
    if any(service in m.moto for m in active):
        from . import moto_backend

        for log, c in logged:
            log.answered(c, "moto")
        moto_backend.attach(client)
        context["mockkit_moto"], context["mockkit_failed"] = True, failed
        return weather.from_moto(model, context)
    stub = paste.aws_stub(
        service,
        op,
        request,
        model.input_shape,
        model.output_shape is not None,
        paste.field_names(model.output_shape),
    )
    stream_name = _stream_member(model)
    if stream_name is not None and model.output_shape is not None:
        names = ", ".join(model.output_shape.members[stream_name].members)
        stub["response"]["$todo"] += f"; `{stream_name}` is a list of events: {stream_name}[{{{names}}}]"
    with active[-1]._lock:
        active[-1].suggested.append(stub)  # for --mockkit-fill, also when a stub for this operation said no
    hint = "" if near else "\n" + paste.text("aws", stub)
    others = sorted({f"{e['service']}.{e['operation']}" for m in active for e in m.entries} - {f"{service}.{op}"})
    text = (
        f"no stub for {service}.{op}\n  params: {request}\n"
        + ("stubs for this operation:\n" + "\n".join(near) if near else "no stub for this operation")
        + (f"\nother stubs: {', '.join(others)}" if others else "")
        + hint
    )
    _keep_error(active, f"{service}.{op}", "no stub", text)
    raise MockError(text)


def _denied(
    active: list[AwsMock], denied: dict, model: OperationModel, request: dict, client: BaseClient | None, logged: list
) -> Any:
    """The answer to a call that `deny` or `policy` refuses. Which rule it was is in a header and in the test report."""
    for log, c in logged:
        log.answered(c, "access")
    target = f"{model.service_model.service_name}.{model.name}"
    said = denied["error"]["code"] if "error" in denied else "an error for each entry"
    for m in active:
        m.refused.append(f"{target} got {said} from mockkit: {denied['hint']}")
    refusal = {k: v for k, v in denied.items() if k != "hint"}
    refusal.update(service=model.service_model.service_name, operation=model.name, _src="access")
    response, parsed = active[-1]._build(refusal, model, request, _is_async(client))
    parsed["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-access"] = denied["hint"]
    return response, parsed


def _own_limit(arn: str) -> int | None:
    from . import moto_backend

    return moto_backend.max_message_size(arn)


def _keep(http_response: Any, parsed: dict, model: OperationModel, context: dict, **_: Any) -> Any:
    if _left(model):
        return None
    rec = context.get("mockkit_record")
    streaming = model.output_shape.serialization.get("payload") if model.has_streaming_output else None
    if rec is not None and inspect.iscoroutinefunction(getattr(parsed.get(streaming), "read", None)):
        return _keep_async(http_response, parsed, model, context, streaming)  # aiobotocore awaits it
    if rec is not None:
        rec._keep(http_response, parsed, model, context)
    if "mockkit_moto" in context:
        from . import moto_backend

        moto_backend.leave_out(model.service_model.service_name, context.get("mockkit_params", {}), parsed)
    if context.get("mockkit_failed"):
        limits.reword(parsed, context["mockkit_failed"])
    weather.after(http_response, parsed, model, context)
    with _STATE["lock"]:
        listeners = [fn for m in _ACTIVE for fn in m.listeners]
        watchers = [fn for m in _ACTIVE for fn in m.watchers]
    if (listeners or watchers) and not getattr(SETUP, "on", False) and http_response.status_code < 300:
        region = context.get("client_region") or "us-east-1"
        params = context.get("mockkit_params", {})
        for fn in watchers:
            fn(model.service_model.service_name, model.name, params, parsed)
        for message in events.sent(
            model.service_model.service_name, model.name, params, parsed, region, _ACTIVE[-1].clock if _ACTIVE else None
        ):
            message.moto = "mockkit_moto" in context
            for fn in listeners:
                fn(message)
    with _STATE["lock"]:
        meetings = [x for m in _ACTIVE for x in m.meetings]
    for meeting in meetings:
        for c in context.get("mockkit_calls", ())[-1:]:
            meeting.hold(c)


async def _keep_async(http_response: Any, parsed: dict, model: OperationModel, context: dict, name: Any) -> None:
    """Record an answer whose body has to be awaited: it is read here, and the code gets a new body with the same
    bytes."""
    data = await parsed[name].read()
    parsed[name] = StreamingBody(io.BytesIO(data), len(data))
    _keep(http_response, parsed, model, context)
    parsed[name] = _body(data, True)


def _untyped(shape: Shape | None, v: Any) -> Any:
    """Typed DynamoDB values -> what TypeSerializer turns back into exactly the same (Decimal, sets and binary kept)."""
    if shape is None:
        return v
    if shape.name == "AttributeValue" and isinstance(v, dict) and len(v) == 1:
        kind, value = next(iter(v.items()))
        if kind == "M":
            return {k: _untyped(shape, x) for k, x in value.items()}
        if kind == "L":
            return [_untyped(shape, x) for x in value]
        if kind == "B":
            return base64.b64decode(value) if isinstance(value, str) else json.dumps(value).encode()
        if kind == "BS":
            return {base64.b64decode(x) if isinstance(x, str) else json.dumps(x).encode() for x in value}
        return _DE.deserialize(v)
    if isinstance(v, dict):
        members = getattr(shape, "members", None)
        inner = getattr(shape, "value", None)
        return {k: _untyped(members.get(k) if members is not None else inner, x) for k, x in v.items()}
    return [_untyped(getattr(shape, "member", None), x) for x in v] if isinstance(v, list) else v


class AwsMock:
    """Serve AWS calls from stub entries. `record=True` lets calls through and keeps what came back.
    Mocks nest: the innermost active one with a matching stub answers."""

    max_calls = 1000

    def __init__(
        self,
        entries: list[dict] | None = None,
        record: bool = False,
        limits: bool | str | None = None,
        complete_answers: bool = False,
    ):
        self.entries: list[dict] = []
        self.record = record
        self.calls: list[dict] = []
        self.recorded: list[dict] = []
        self.clock = Clock()  # replaced by the Kit's own: event times and delays read it
        # refuse requests over the documented AWS limits (mockkit.limits); "warn": say so and answer all the same;
        # None: the mock around this one says it, and with none around it they are refused
        self.limits: bool | str | None = None if limits is None else limits_mode(limits, "AwsMock")
        self.refused: list[str] = []  # what the limits and permissions refused, for the test report
        self.access = access.Access()  # `deny` and `policy`
        self.complete_answers = complete_answers  # required output members must be there; `partial` lets a stub out
        self.regions: set[str] = set()  # Regions the recorded calls went to, for the recording header
        self.suggested: list[dict] = []  # a stub to start from for each call no stub answered (--mockkit-fill)
        self.notes: list[str] = []  # doubts about stubs that load all the same, for the end report and `mockkit check`
        self.memory = Memory()
        self.transactions = DataApiTransactions()  # the ids the RDS Data API has given out
        self.weather = weather.Weather()  # calm; replaced by the Kit's
        self.moto: tuple[str, ...] = ()  # services moto answers when no stub matches
        self.leave: frozenset[str] = frozenset()  # services another tool answers: their calls are not touched
        self.simulators: dict[str, Any] = {}  # service -> the simulator that answers then, instead of moto
        self.log: CallLog | None = None  # the Kit's numbered list of AWS and HTTP calls
        self.errors: list[tuple[tuple[int, str], str, str, str]] = []  # ((id, name), target, kind, text) of failures
        self.expected: list[tuple[tuple[int, str], str, str, str]] = []  # those a kit.expect_no_stub() block took
        self.busy = 0  # answers being worked out right now (answer functions run outside every lock)
        self.listeners: list[Any] = []  # called with each message a successful call sent (see events.py)
        self.watchers: list[Any] = []  # called with every successful call: service, operation, request, answer
        self.meetings: list[Any] = []  # races.Meeting: calls that wait for each other, with their answers ready
        self._lock = threading.Lock()
        self.add(entries or [])

    def add(self, entries: list[dict]) -> None:
        """Entries are copied, so one stub list can be reused by many tests without sharing use counts."""
        n = len(self.entries)
        for i, e in enumerate(entries):
            e = copy.deepcopy(e)
            if "_src" in e:
                e["_used"] = 0
            prepare(e, "aws", f"inline#aws[{n + i}]")
            if e["service"] in self.leave:
                raise MockError(
                    f"{e['_src']}: {e['service']} is left to another tool (leave=, mockkit_leave), so this would never "
                    f"answer: remove this stub, or take {e['service']} out of the list"
                )
            e["_complete"] = bool(e.get("complete", self.complete_answers and not e.get("partial")))
            check_entry(e)
            if "match" in e:  # normalise once to the JSON form requests are compared in (plain -> typed too)
                e["_match"] = self._normal(e, e["match"])
            if e.get("strict_pages"):
                self._add_page(e)
            self.memory.declare(e)
            self.notes += [note for note in (undeclared_code(e), _other_region(e)) if note]
            with self._lock:
                self.entries.append(e)

    def _add_page(self, e: dict) -> None:
        """A `strict_pages` stub is the next page of the one before it when that one's answer holds a token, else the
        first page of a new listing."""
        target = f"{e['service']}.{e['operation']}"
        pager = _paginator(e["service"], e["operation"])
        if pager is None:
            raise MockError(
                f"{e['_src']}: `strict_pages`: {target} has no pages (no paginator in botocore, no NextToken)"
            )
        if "paged" in e:
            raise MockError(f"{e['_src']}: `paged` makes the pages of its list itself; leave `strict_pages` out")
        if not isinstance(e.get("response"), dict):
            raise MockError(f"{e['_src']}: `strict_pages` needs a `response`: the token in it leads to the next page")
        more = pager.get("more_results")
        if more and jmespath.search(more, e["response"]) is None:
            tokens = [t for t in _several(pager["output_token"]) if e["response"].get(t)]
            if tokens:
                raise MockError(
                    f"{e['_src']}: `strict_pages`: the answer holds {', '.join(tokens)} without `{more}`: AWS sends "
                    f"`{more}: true` with it, and botocore's paginator stops where it is missing"
                )
        same = [x for x in self.entries if "_page" in x and f"{x['service']}.{x['operation']}" == target]
        if same and next_tokens(pager, same[-1]["response"]):
            e["_listing"], e["_page"] = same[-1]["_listing"], same[-1]["_page"] + 1
        else:
            e["_listing"], e["_page"] = _Listing(pager), 1

    @staticmethod
    def _normal(e: dict, match: dict) -> Any:
        model = service_model(e["service"]).operation_model(e["operation"])
        try:
            return to_json(model.input_shape, to_wire(model.input_shape, match, bool(e.get("plain"))))
        except (ValueError, TypeError):  # e.g. a blob given as text: compare as written
            return match

    # -- lifecycle -------------------------------------------------------------------------------------------
    def __enter__(self) -> AwsMock:
        with _STATE["lock"]:
            if _STATE["patch"] is None:
                original = BaseClient._make_api_call

                def wrapper(client: BaseClient, operation_name: str, api_params: dict) -> Any:
                    _attach(client)
                    if not any(m.record for m in _ACTIVE):
                        aws_defaults.sign(client)
                    return original(client, operation_name, api_params)

                patchers = [mock.patch.object(BaseClient, "_make_api_call", wrapper)]
                patchers += _async_patchers()
                patchers += _waiter_patchers()
                patchers.append(_token_patcher())
                for p in patchers:
                    p.start()
                _STATE["patch"] = patchers
            _ACTIVE.append(self)
        return self

    def __exit__(self, *exc: Any) -> None:
        with _STATE["lock"]:
            if self in _ACTIVE:
                _ACTIVE.remove(self)
            if not _ACTIVE and _STATE["patch"] is not None:
                for p in _STATE["patch"]:
                    p.stop()
                _STATE["patch"] = None
                # handlers are not unregistered: changing a client's event emitter while another thread calls
                # it is unsafe, and with no active mock the handlers return at once

    def unused(self) -> list[str]:
        return unused(self.entries) + self.access.unused()

    def _find(self, model: OperationModel, params: dict, near: list[str], region: str = "us-east-1") -> dict | None:
        service, op = model.service_model.service_name, model.name
        dropped = False  # a token was dropped: no listing answers, also not a later one with the same match
        with self._lock:
            again = jobs.started_before(self.entries, service, op, params, region)
            if again is not None:
                return self._filled(again)
            for e in self.entries:
                if e["service"] != service or e["operation"] != op:
                    continue
                if e.get("region") and e["region"] != region:  # AWS answers the resource's not-found error here
                    near.append(f"  {e['_src']}: the stub is for Region {e['region']}, the client is in {region}")
                    continue
                first = e.get("_page") == 1  # looked at when used up too: it is the one that knows of a dropped token
                if not available(e) and not first:
                    near.append(f"  {e['_src']}: used up (times={e['times']})")
                    continue
                try:
                    expected = self._expected(e)
                except Unset as unset:
                    near.append(f"  {e['_src']}: needs ${{{unset}}}, which no earlier call has set")
                    continue
                if matches(expected, params) or matches(expected, _without_accounts(params)):
                    if "_page" in e:
                        listing = e["_listing"]
                        own = any(name in e.get("match", {}) for name in listing.names)
                        why = listing.refuses(e["_page"], params, own)
                        if first and why and listing.dropped is not None:
                            dropped = dropped or not any(name in params for name in listing.names)
                        if why is None and dropped:
                            why = "not looked at: the token of an earlier listing was dropped"
                        if why is None and not available(e):
                            why = f"used up (times={e['times']})"
                        if why:
                            near.append(f"  {e['_src']}: {why} (strict_pages)")
                            continue
                    self.memory.bind(expected, params, e["_src"])
                    if e.get("remember"):
                        self.memory.remember(e, _untyped(model.input_shape, params) if e.get("plain") else params)
                    hit = self._filled(e)  # with this call's values, before another thread's call changes them
                    replaced(self.entries, e, lambda x: self._would_answer(x, service, op, params, region))
                    e["_used"] += 1
                    jobs.keep_token(e, params, region)
                    return hit
                else:
                    near.append(f"  {e['_src']}: {mismatch(expected, params)}")
        return None

    def _expected(self, e: dict) -> Any:
        """The `match` in the form requests have, with remembered values put in (raises Unset)."""
        if not self.memory.used_in(e.get("match")):
            return e.get("_match", e.get("match", {}))
        found = self.memory.resolve(e["match"])
        return self._normal(e, found if e.get("plain") else jsonable(found))

    def _would_answer(self, e: dict, service: str, op: str, params: dict, region: str) -> bool:
        if (e["service"], e["operation"]) != (service, op) or e.get("region", region) != region:
            return False
        try:
            expected = self._expected(e)
        except Unset:
            return False
        return matches(expected, params) or matches(expected, _without_accounts(params))

    def _filled(self, e: dict) -> dict:
        """The entry with remembered values put into its response."""
        if not self.memory.used_in(e.get("response")):
            return e
        try:
            found = self.memory.resolve(e["response"])
        except Unset as unset:
            raise MockError(f"{e['_src']}: the response needs ${{{unset}}}, which no earlier call has set") from None
        return {**e, "response": found if e.get("plain") else jsonable(found)}

    def _call_answer(self, e: dict, model: OperationModel, params: dict) -> Any:
        """Run an answer function (Mockito's thenAnswer) on a copy of the request, outside every lock. Its error
        names the function and is kept for the end of the test, like a missing stub in another thread."""
        request = copy.deepcopy(_untyped(model.input_shape, params) if e.get("plain") else params)
        try:
            return e["_answer"](request)
        except (ClientError, BotoCoreError):  # an AWS error the function answers with (an Answer may throw)
            raise
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as err:  # also pytest.fail(), which is not an Exception
            if isinstance(err, Exception) and (e["service"], e["operation"]) == ("lambda", "Invoke"):
                # a function that raises is not a failed call: AWS answers 200 with FunctionError and the error JSON
                return {
                    "StatusCode": 200,
                    "FunctionError": "Unhandled",
                    "Payload": {
                        "errorMessage": str(err),
                        "errorType": type(err).__name__,
                        "requestId": "00000000-0000-4000-8000-000000000000",
                        # as the Python runtime writes it (recorded: fidelity/recorded/aws/pricing_error.json), from
                        # the function's own first frame on
                        "stackTrace": traceback.format_list(traceback.extract_tb(err.__traceback__)[1:]),
                    },
                }
            text = f"{e['_label']} raised {type(err).__name__}: {err}"
            with self._lock:
                thread = (threading.get_ident(), threading.current_thread().name)
                self.errors.append((thread, f"{e['service']}.{e['operation']}", "answer", text))
            if isinstance(err, Exception):
                raise MockError(text) from err
            raise

    def _build(self, e: dict, model: OperationModel, params: dict, is_async: bool = False) -> tuple:
        plain = bool(e.get("plain"))
        if (
            "_choose" in e and "error" not in e
        ):  # the answer depends on the request: {"response": ...} or {"error": ...}
            e = {**{k: v for k, v in e.items() if k not in ("response", "error")}, **e["_choose"](e, params)}
        if "error" in e:
            err = e["error"]
            sm, code = model.service_model, str(err["code"])
            shape = _error_shape(sm, code)
            status = int(err["status"]) if "status" in err else _default_status(sm, shape, code)
            parsed = to_wire(shape, dict(err.get("extra", {})), plain) if shape else dict(err.get("extra", {}))
            parsed["Error"] = {**_wire_error(sm, shape, code), "Message": err.get("message", "")}
            parsed["ResponseMetadata"] = _meta(status)
            return AWSResponse(None, status, {}, None), parsed
        kind = params.get("InvocationType") if (e["service"], e["operation"]) == ("lambda", "Invoke") else None
        if "from_document" in e:
            from .textract import build

            body = build(e, model.name, params)
        elif "_answer" in e and kind == "DryRun":  # AWS checks the call and does not run the function
            body = {}
        elif "_answer" in e:
            body = self._call_answer(e, model, params)
        else:
            body = copy.deepcopy(jobs.page(e, params) if "paged" in e else e.get("response", {}))
        parsed = wire_response(e, model, body, is_async)
        status = int(model.http.get("responseCode") or 200)  # S3 DeleteObject 204, Lambda CreateFunction 201
        if kind in LAMBDA_NO_REPLY:
            # Event and DryRun never return the function's answer, whatever the stub says (checked on AWS, 2026-12-20)
            status = LAMBDA_NO_REPLY[kind]
            parsed["StatusCode"] = status
            parsed["Payload"] = _body(b"", is_async)
            for key in ("FunctionError", "LogResult", "ExecutedVersion"):
                parsed.pop(key, None)
        if "_page" in e:
            found = next_tokens(_paginator(e["service"], e["operation"]) or {}, parsed)
            members = model.input_shape.members if model.input_shape else {}
            with self._lock:
                e["_listing"].answered(e["_page"], {k: to_json(members.get(k), v) for k, v in found.items()})
        parsed["ResponseMetadata"] = _meta(status)
        return AWSResponse(None, status, {}, None), parsed

    def _keep(self, http_response: Any, parsed: dict, model: OperationModel, context: dict, **_: Any) -> None:
        params = to_json(model.input_shape, context.get("mockkit_params", {}))
        if model.input_shape is not None:  # botocore auto-fills idempotency tokens with a fresh UUID per call
            for name, member in model.input_shape.members.items():
                if member.metadata.get("idempotencyToken"):
                    params.pop(name, None)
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
            shape = _error_shape(model.service_model, str(err.get("Code", "")))
            entry["error"] = {
                "code": err.get("Code"),
                "message": err.get("Message", ""),
                "status": http_response.status_code,
            }
            known = _known_codes(model.service_model)
            if err.get("Code") not in known and not re.fullmatch(r"[3-5][0-9][0-9]", str(err.get("Code"))):
                entry["error"]["unmodeled"] = True  # real, but not in the botocore model: keep it loadable
            if body:
                entry["error"]["extra"] = to_json(shape, body)
        else:
            if streaming and isinstance(parsed.get(streaming), StreamingBody):
                data = parsed[streaming].read()
                parsed[streaming] = StreamingBody(io.BytesIO(data), len(data))
                body[streaming] = StreamingBody(io.BytesIO(data), len(data))
            entry["response"] = to_json(model.output_shape, body)
        with self._lock:
            self.recorded.append(entry)
            self.regions.add(context.get("client_region") or "us-east-1")


ARN_ACCOUNT = re.compile(r"(arn:aws[a-z-]*:[^:\s\"]*:[^:\s\"]*:)[0-9]{12}(?=:)")
ACCOUNT_KEYS = {"Account", "AccountId", "OwnerId", "AwsAccountId", "account_id"}
ACCESS_KEY = re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b")
QUEUE_URL = re.compile(r"(https://sqs\.[a-z0-9-]+\.amazonaws\.com/)[0-9]{12}/")
SECRET_KEYS = {
    "MasterUserPassword",
    "TemporaryPassword",
    "NewPassword",
    "PrivateKey",
    "WebIdentityToken",
    "SAMLAssertion",
    "SecretAccessKey",
    "SessionToken",
    "SecretString",
    "SecretBinary",
    "Plaintext",
    "Password",
    "ClientSecret",
    "AccessToken",
    "IdToken",
    "RefreshToken",
    "AuthorizationToken",
}


def _without_accounts(v: Any, key: str = "") -> Any:
    """A request the way a recording stores it: account ids in ARNs, queue URLs and account fields replaced, so a
    recording made in one account replays in the code's own account. Nothing else is touched."""
    if isinstance(v, dict):
        return {k: _without_accounts(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [_without_accounts(x, key) for x in v]
    if isinstance(v, str):
        if key in ACCOUNT_KEYS and re.fullmatch(r"[0-9]{12}", v):
            return "123456789012"
        return QUEUE_URL.sub(r"\g<1>123456789012/", ARN_ACCOUNT.sub(r"\g<1>123456789012", v))
    return v


def scrub(v: Any, key: str = "", in_match: bool = False) -> Any:
    """Recordings go to git: secret fields -> "REDACTED", account ids in ARNs and account fields -> 123456789012.
    Other 12-digit numbers are left alone."""
    if key in SECRET_KEYS:  # in a request match, keep "was sent" without the value
        return {"$exists": True} if in_match else "REDACTED"
    if isinstance(v, dict):
        if v.get("Type") == "SecureString" and "Value" in v:  # SSM parameters
            v = {**v, "Value": {"$exists": True} if in_match else "REDACTED"}
        return {k: scrub(x, k, in_match) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub(x, key, in_match) for x in v]
    if isinstance(v, str):
        if key in ACCOUNT_KEYS and re.fullmatch(r"[0-9]{12}", v):
            return "123456789012"
        v = ARN_ACCOUNT.sub(r"\g<1>123456789012", v)
        v = QUEUE_URL.sub(r"\g<1>123456789012/", v)
        return ACCESS_KEY.sub(r"\g<1>EXAMPLEEXAMPLE00", v)
    return v


def _mockkit_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("mockkit")
    except PackageNotFoundError:  # not installed (run from a checkout)
        return "unknown"


def write_recording(path: Path, recorded: list[dict], regions: Any = ()) -> None:
    """Replace the `aws` section of a mock file with recorded calls (http and other keys are kept).
    Stable output (sorted keys, the style the file has) so a re-record shows real changes in the diff."""
    from .fmt import in_style_of

    old = path.read_text(encoding="utf-8") if path.exists() else None
    doc = json.loads(old) if old is not None else {}
    doc["aws"] = [{k: scrub(v, in_match=(k == "match")) for k, v in entry.items()} for entry in recorded]
    doc["recorded"] = {
        "botocore": botocore.__version__,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "mockkit": _mockkit_version(),
        "regions": sorted(regions),
    }
    path.write_text(in_style_of(old, doc, sort_keys=True), encoding="utf-8")
