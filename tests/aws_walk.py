"""Walk every operation of every boto3 service through mockkit, with no network.

For each operation:
  1. call it with the smallest valid request and no stub: mockkit must raise MockError and suggest a stub;
  2. put a generated answer (every field filled) into that suggested stub and call again: the stub must match,
     and the parsed result must equal the answer. An event-stream field gets one event, which is read back.

    uv run python tests/aws_walk.py            print the totals
    uv run python tests/aws_walk.py --write    rewrite docs/services.md from this run

`tests/test_all_services.py` runs the same walk and fails when docs/services.md is out of date."""

from __future__ import annotations

import json
import os
import sys
import warnings
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "services.md"
OK, STREAM, NO_REQUEST, NO_METHOD = "ok", "ok, event stream", "no request built", "no boto3 method"
COMMON = (
    "s3 dynamodb sts lambda sqs secretsmanager bedrock-runtime iam ssm sns kms events stepfunctions logs kinesis "
    "ec2 rds cloudformation athena cognito-idp cloudwatch ses sesv2 ecs ecr rds-data apigateway dynamodbstreams "
    "route53 cloudfront acm firehose glue batch redshift-data appconfigdata comprehend rekognition translate "
    "textract opensearch"
).split()


def _env() -> None:
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        os.environ[k] = "testing"
    os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    for k in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        os.environ.pop(k, None)
    warnings.simplefilter("ignore")


def gen_in(shape: Any, service: str, name: str = "") -> Any:
    """The smallest request botocore accepts: required members only, shortest lengths."""
    t = shape.type_name
    if t == "structure":
        if shape.name == "AttributeValue" and service == "dynamodb":
            return {"S": "x"}
        if getattr(shape, "is_tagged_union", False):
            k = next(iter(shape.members))
            return {k: gen_in(shape.members[k], service, k)}
        return {k: gen_in(shape.members[k], service, k) for k in shape.required_members}
    if t == "list":
        least = shape.metadata.get("min", 0)
        if service in ("sqs", "sns") and name.endswith("Entries"):  # the model has no minimum; AWS: EmptyBatchRequest
            least = 1
        return [gen_in(shape.member, service, name) for _ in range(least)]
    if t == "map":
        keys = shape.key.enum or ["k" * max(1, shape.key.metadata.get("min", 1)) + str(i) for i in range(9)]
        return {keys[i]: gen_in(shape.value, service) for i in range(shape.metadata.get("min", 0))}
    if t == "string":
        if shape.enum:
            return shape.enum[0]
        low = name.lower()
        if "bucket" in low:
            return "my-bucket"
        if "accountid" in low:
            return "123456789012"
        if "arn" in low:
            arn = f"arn:aws:{service}:us-east-1:123456789012:thing/abc"
            return arn + "d" * max(0, shape.metadata.get("min", 0) - len(arn))
        return "x" * max(1, shape.metadata.get("min", 1))
    if t in ("integer", "long"):
        return max(1, shape.metadata.get("min", 1))
    if t in ("float", "double"):
        return float(max(1, shape.metadata.get("min", 1)))
    if t == "boolean":
        return True
    if t == "timestamp":
        return datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    if t == "blob":
        return b"\x00\x01"
    return {}


def gen_out(shape: Any, plain: bool | None, seen: tuple = (), streaming: str | None = None, top: bool = False) -> Any:
    """An answer in mock-file form with every field filled. A shape met a second time gets its required fields
    only, and nothing the third time, so a shape that holds itself ends. `plain` is None outside DynamoDB."""
    t = shape.type_name
    if t == "structure":
        if shape.name == "AttributeValue" and plain is not None:
            return "x" if plain else {"S": "x"}
        if seen.count(shape.name) >= 2:
            return None
        if getattr(shape, "is_document_type", False):
            return {"a": 1}
        members = list(shape.members.items())
        if getattr(shape, "is_tagged_union", False):
            members = members[:1]
        elif shape.name in seen:
            members = [(k, m) for k, m in members if k in shape.required_members]
        out = {}
        for k, m in members:
            if m.serialization.get("eventstream"):
                event = next(n for n, e in m.members.items() if not e.metadata.get("exception"))
                body = gen_out(m.members[event], plain, seen + (shape.name,))
                out[k] = [{event: {} if body is None else body}]
            elif top and k == streaming:
                out[k] = "text"
            else:
                v = gen_out(m, plain, seen + (shape.name,))
                if v is not None:
                    out[k] = v
        return out
    if t == "list":
        v = gen_out(shape.member, plain, seen)
        return [] if v is None else [v]
    if t == "map":
        v = gen_out(shape.value, plain, seen)
        return {} if v is None else {(shape.key.enum[0] if shape.key.enum else "k"): v}
    if t == "string":
        return shape.enum[0] if shape.enum else "x"
    if t in ("integer", "long"):
        return 1
    if t in ("float", "double"):
        return 1.5
    if t == "boolean":
        return True
    if t == "timestamp":
        return "2026-01-02T03:04:05+00:00"
    if t == "blob":
        return "AAE="
    return {"a": 1}


def _typed(v: Any) -> Any:
    """A plain DynamoDB stub answers typed values ({"S": "x"}): bring them back to the plain form to compare."""
    if isinstance(v, dict):
        return "x" if v == {"S": "x"} else {k: _typed(x) for k, x in v.items()}
    return [_typed(x) for x in v] if isinstance(v, list) else v


def walk(name: str) -> list[tuple[str, str, str, str, str]]:
    """(service, operation, wire format, result, note) for every operation of one service."""
    _env()
    import boto3
    from botocore import xform_name
    from botocore.config import Config

    from mockkit import AwsMock, MockError
    from mockkit.aws import to_json

    client = boto3.client(name, config=Config(retries={"total_max_attempts": 1}))
    sm = client.meta.service_model
    service = sm.metadata.get("signingName") or sm.metadata.get("endpointPrefix") or name
    rows = []
    for op in sm.operation_names:
        model = sm.operation_model(op)
        fn = getattr(client, xform_name(op), None)
        if fn is None:
            rows.append((name, op, sm.protocol, NO_METHOD, ""))
            continue
        result, note = OK, ""
        params = gen_in(model.input_shape, service) if model.input_shape else {}
        with AwsMock([]) as m:
            try:
                fn(**params)
                result, note = "FAIL", "a call with no stub returned"
            except MockError:
                pass
            except Exception as e:  # botocore refused the generated request before mockkit was asked
                result, note = NO_REQUEST, f"{type(e).__name__}: {str(e).splitlines()[-1][:120]}"
            stub = m.suggested[-1] if m.suggested else None
        if result == OK and stub is None:
            result, note = "FAIL", "no stub was suggested"
        if result == OK:
            stub = json.loads(json.dumps(stub))  # a suggestion is plain JSON
            stub.pop("$todo", None)
            stub.pop("response", None)
            want = None
            members = model.output_shape.members.items() if model.output_shape else []
            stream = next((k for k, s in members if s.serialization.get("eventstream")), None)
            if model.output_shape is not None:
                streaming = model.output_shape.serialization.get("payload") if model.has_streaming_output else None
                plain = bool(stub.get("plain")) if service == "dynamodb" else None
                want = gen_out(model.output_shape, plain, streaming=streaming, top=True)
                stub["response"] = want
            try:
                with AwsMock([stub]) as m:
                    got = fn(**params)
                    left = m.unused()
            except Exception as e:
                result, note = "FAIL", f"{type(e).__name__}: {str(e)[:200]}"
            else:
                got.pop("ResponseMetadata", None)
                if stream is not None:
                    events = list(got.pop(stream))
                    if len(events) != 1 or list(events[0]) != list(want[stream][0]):
                        result, note = "FAIL", f"event stream gave {events!r}"
                    want = {k: v for k, v in want.items() if k != stream}
                    result = STREAM if result == OK else result
                back = to_json(model.output_shape, got)
                if stub.get("plain"):
                    back = _typed(back)
                if left:
                    result, note = "FAIL", f"the suggested stub did not match: {left}"
                elif want is not None and back != want:
                    result, note = "FAIL", "the result differs from the answer in the stub"
        rows.append((name, op, sm.protocol, result, note.replace("\n", " ")))
    return rows


def walk_all(workers: int = 8) -> list[tuple[str, str, str, str, str]]:
    _env()
    import boto3

    services = boto3.session.Session().get_available_services()
    with ProcessPoolExecutor(max_workers=workers) as ex:
        return [row for rows in ex.map(walk, services, chunksize=4) for row in rows]


def page(rows: list[tuple[str, str, str, str, str]]) -> str:
    import botocore

    total, n = len(rows), Counter(r[3] for r in rows)
    services = sorted({r[0] for r in rows})
    by: dict[str, Counter] = {}
    for r in rows:
        by.setdefault(r[0], Counter())[r[3]] += 1
    proto = Counter(r[2] for r in rows)
    worked = n[OK] + n[STREAM]
    lines = [
        "# Which AWS services work",
        "",
        "<!-- Written by `uv run python tests/aws_walk.py --write`. Do not edit by hand: a test compares this page",
        "     with a fresh run. -->",
        "",
        "mockkit answers a call before it is sent, using botocore's own description of each service. The main path",
        "needs no code per service. A few things do need their own code, and have it: event streams, waiters,",
        "streaming bodies and DynamoDB's plain values.",
        "",
        "We check this instead of claiming it. A script calls every operation of every service that boto3 knows:",
        "first with no stub, which must fail and suggest a stub; then with that stub and a generated answer in it,",
        "which must come back unchanged.",
        "",
        f"botocore {botocore.__version__}: {len(services)} services, {total:,} operations.",
        "",
        "| Result | Operations |",
        "|---|---:|",
        f"| The stub round trip passes | {n[OK]:,} |",
        f"| It passes, and the answer holds an event stream (Bedrock ConverseStream, S3 Select, ...) | {n[STREAM]:,} |",
        f"| Not checked: the script could not build a request that botocore accepts | {n[NO_REQUEST]:,} |",
        f"| Not possible: boto3 has no method for a two-way stream | {n[NO_METHOD]:,} |",
        f"| Fails | {n['FAIL']:,} |",
        f"| **Total** | **{total:,}** |",
        "",
        f"So {worked:,} of {total:,} operations ({worked / total:.1%}) pass.",
        "",
        "> [!IMPORTANT]",
        "> This is a round trip of a stub, not a test of AWS. It shows that mockkit takes the call, suggests a stub",
        "> that matches, and hands your answer back in the form boto3 gives. It does not show that real AWS answers",
        "> the way your stub says: mockkit checks an answer's field names and types, not its values.",
        ">",
        "> A stub answers one call and keeps nothing. Nothing is stored between calls, and no condition, permission,",
        "> queue delivery rule or state machine is run. For that, name the service in `moto=[...]` or declare",
        "> `resources` in the mock file ([setting up a test](setup.md)), or record real answers with",
        "> `--mockkit-record` ([recording](recording.md)).",
        "",
        "## Common services",
        "",
        "The services used most in Python code, by download counts of the per-service type packages and the service",
        "lists of moto and LocalStack (checked December 2026).",
        "",
        "| Service | Operations | Pass | Not checked |",
        "|---|---:|---:|---:|",
    ]
    for s in COMMON:
        if s in by:
            c = by[s]
            lines.append(f"| `{s}` | {sum(c.values())} | {c[OK] + c[STREAM]} | {c[NO_REQUEST] + c[NO_METHOD]} |")
    lines += [
        "",
        "What people use on these services is tested too, in",
        "[tests/test_service_features.py](../tests/test_service_features.py): paginators, waiters (no sleep while a",
        "mock is on), `upload_file` and `download_file` with multipart, presigned URLs, `boto3.resource`, streaming",
        "bodies, event streams, retries, error classes, async clients and botocore's own answer handlers.",
        "",
        "## By wire format",
        "",
        "| Wire format | Operations |",
        "|---|---:|",
        *[f"| {p} | {c:,} |" for p, c in sorted(proto.items(), key=lambda x: -x[1])],
        "",
        "The wire format does not matter to mockkit, because no request is put on the wire.",
        "",
        "## Operations that were not checked",
        "",
        "The script builds the smallest request it can. For these operations botocore refused that request before",
        "mockkit was asked (an ARN of the wrong kind, a text that is too short), so they are not counted as passing.",
        "",
        "| Service | Operations |",
        "|---|---|",
    ]
    skipped: dict[str, list[str]] = {}
    for r in rows:
        if r[3] in (NO_REQUEST, NO_METHOD):
            skipped.setdefault(r[0], []).append(r[1] + (" (no boto3 method)" if r[3] == NO_METHOD else ""))
    lines += [f"| `{s}` | {', '.join(ops)} |" for s, ops in sorted(skipped.items())]
    failed = [r for r in rows if r[3] == "FAIL"]
    if failed:
        lines += ["", "## Failing", "", "| Service | Operation | Why |", "|---|---|---|"]
        lines += [f"| `{r[0]}` | {r[1]} | {r[4]} |" for r in failed]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))
    all_rows = walk_all()
    text = page(all_rows)
    if "--write" in sys.argv:
        PAGE.write_text(text, encoding="utf-8")
    print(Counter(r[3] for r in all_rows))
    for row in all_rows:
        if row[3] == "FAIL":
            print(*row, sep="\t")
