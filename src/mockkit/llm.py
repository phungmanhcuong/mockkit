"""Realistic fake records from an OpenAI model (Responses API, Structured Outputs), cached to a JSON file.

Tests read the cache only; the model is called when a record set is missing or `refresh=True`, and never in CI
unless MOCKKIT_ALLOW_LLM=1. Every record is validated against the original schema before it is cached.
The API key comes from OPENAI_API_KEY and is never written anywhere.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import jsonschema

from .spec import MockError

# Structured Outputs strict subset (developers.openai.com/api/docs/guides/structured-outputs, Dec 2026):
# minLength/maxLength are not listed, so they are dropped here and enforced by the jsonschema check after the call.
KEEP = {
    "type",
    "properties",
    "required",
    "items",
    "enum",
    "const",
    "description",
    "anyOf",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "pattern",
    "format",
}
FORMATS = {"date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6", "uuid"}
DEFAULT_MODEL = "gpt-6-luna"  # cheapest active model on 2 Dec 2026; gpt-5-mini/nano shut down 11 Dec 2026
DEFAULT_EFFORT = "none"


def merge_all_of(s: dict) -> dict:
    """allOf parts and the schema's own keywords merged (inputs are not changed)."""
    from .openapi import flatten_all_of

    return flatten_all_of(s)


from .spec import env_flag as _flag  # noqa: E402


def strict_schema(s: Any) -> Any:
    """JSON Schema -> the Structured Outputs strict subset: every object closed, every property required
    (optional ones become nullable), oneOf -> anyOf, allOf merged, unknown keywords dropped."""
    if not isinstance(s, dict):
        return s
    s = merge_all_of(copy.deepcopy(s))
    t = s.get("type")
    if isinstance(t, list):  # ["object", "null"] -> anyOf, so the object part can be made strict
        rest = [x for x in t if x != "null"]
        branches = [strict_schema({**s, "type": x}) for x in rest] + ([{"type": "null"}] if "null" in t else [])
        return branches[0] if len(branches) == 1 else {"anyOf": branches}
    if isinstance(s.get("additionalProperties"), dict) and not s.get("properties"):
        raise MockError(
            "a free-form map (additionalProperties schema, no properties) cannot be expressed in "
            "Structured Outputs strict mode; give the object fixed properties"
        )
    if "oneOf" in s:
        s["anyOf"] = s.pop("oneOf")
    out = {k: v for k, v in s.items() if k in KEEP}
    if out.get("format") not in FORMATS:
        out.pop("format", None)
    if "anyOf" in out:
        out["anyOf"] = [strict_schema(x) for x in out["anyOf"]]
    if "items" in out:
        out["items"] = strict_schema(out["items"])
    if out.get("type") == "object" or "properties" in out:
        props = out.get("properties", {})
        req = set(s.get("required", []))
        out["properties"] = {
            k: strict_schema(v) if k in req else {"anyOf": [strict_schema(v), {"type": "null"}]}
            for k, v in props.items()
        }
        out["required"] = list(props)
        out["additionalProperties"] = False
        out["type"] = "object"
    return out


def _allows_null(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return True
    t = schema.get("type")
    return (
        t == "null"
        or (isinstance(t, list) and "null" in t)
        or ("const" in schema and schema["const"] is None)
        or any(_allows_null(x) for x in schema.get("anyOf", []) + schema.get("oneOf", []) if isinstance(x, dict))
        or None in schema.get("enum", [0])
    )


def _drop_nulls(record: Any, schema: Any) -> Any:
    """Optional properties came back as null (strict mode needs them all); drop them unless null is allowed."""
    if isinstance(record, dict) and isinstance(schema, dict):
        schema = merge_all_of(schema)
        branches = [
            b for b in schema.get("anyOf", []) + schema.get("oneOf", []) if isinstance(b, dict) and b.get("properties")
        ]
        if branches and not schema.get("properties"):  # union or nullable object: use the object branch
            schema = merge_all_of(branches[0])
        props, req = schema.get("properties", {}), set(schema.get("required", []))
        return {
            k: _drop_nulls(v, props.get(k))
            for k, v in record.items()
            if v is not None or k in req or _allows_null(props.get(k))
        }
    if isinstance(record, list) and isinstance(schema, dict):
        return [_drop_nulls(v, schema.get("items")) for v in record]
    return record


def _key(schema: dict, count: int, hint: str) -> str:
    """The model is metadata, not part of the key: changing the default model must not empty every cache."""
    blob = json.dumps({"schema": schema, "count": count, "hint": hint}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def call_openai(schema: dict, count: int, hint: str, model: str) -> tuple[list, dict]:
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise MockError("OPENAI_API_KEY is not set and the record set is not in the cache")
    wrapper = {
        "type": "object",
        "properties": {"records": {"type": "array", "items": strict_schema(schema)}},
        "required": ["records"],
        "additionalProperties": False,
    }
    prompt = (
        f"Generate exactly {count} realistic, varied test records that fit the schema. "
        f"Use plausible but fictional values (no real people, emails at example.com). "
        f"Include some edge cases (long text, unicode, boundary numbers) where the schema allows. {hint}"
    )
    payload: dict = {
        "model": model,
        "input": prompt,
        "store": False,
        "max_output_tokens": int(os.environ.get("MOCKKIT_MAX_OUTPUT_TOKENS", "16000")),
        "text": {"format": {"type": "json_schema", "name": "records", "schema": wrapper, "strict": True}},
    }
    effort = os.environ.get("MOCKKIT_OPENAI_REASONING") or (DEFAULT_EFFORT if model == DEFAULT_MODEL else None)
    if effort:  # only for reasoning models; others reject the parameter
        payload["reasoning"] = {"effort": effort}
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    req = urllib.request.Request(
        f"{base}/responses",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        with e:  # close the error response (Python 3.14 warns about the leak)
            detail = e.read()[:500].decode("utf-8", "replace")
        raise MockError(f"OpenAI {e.code}: {detail}") from None
    if resp.get("status") != "completed":
        raise MockError(f"OpenAI response {resp.get('status')}: {resp.get('incomplete_details')}")
    parts = [c for item in resp.get("output", []) if item.get("type") == "message" for c in item.get("content", [])]
    refusal = [c.get("refusal") for c in parts if c.get("type") == "refusal"]
    if refusal:
        raise MockError(f"OpenAI refused: {refusal[0]}")
    text = "".join(c.get("text", "") for c in parts if c.get("type") == "output_text")
    return json.loads(text)["records"], resp.get("usage", {})


def fake(
    schema: dict,
    count: int = 5,
    cache: str | Path = "fake_data.json",
    hint: str = "",
    model: str | None = None,
    refresh: bool = False,
) -> list:
    """Return `count` records for `schema`: from the cache file, else from the model (then cached)."""
    model = model or os.environ.get("MOCKKIT_OPENAI_MODEL", DEFAULT_MODEL)
    path = Path(cache)
    store = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    k = _key(schema, count, hint)
    if k in store and not refresh:
        return store[k]["records"]
    if _flag("CI") and not _flag("MOCKKIT_ALLOW_LLM"):
        raise MockError(f"fake data {k} is not in {path}; generate it locally and commit the file")
    records, usage = call_openai(schema, count, hint, model)
    records = [_drop_nulls(r, schema) for r in records]
    v = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)
    errors = [f"record {i}: {e.message}" for i, r in enumerate(records) for e in v.iter_errors(r)]
    if errors or len(records) != count:
        raise MockError(f"model output rejected ({len(records)} of {count} records): {errors[:5]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    store = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}  # re-read: keep parallel writes
    store[k] = {"model": model, "hint": hint, "usage": usage, "records": records}
    with tempfile.NamedTemporaryFile("w", dir=path.parent, suffix=".tmp", delete=False, encoding="utf-8") as tmp:
        tmp.write(json.dumps(store, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(tmp.name, path)  # atomic: a reader never sees half a file
    return records
