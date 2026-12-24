"""OpenAPI 3.0/3.1 -> HTTP stub entries (examples first, else seeded values from the schema), and a contract check
that every hand-written or generated JSON response fits the documented schema."""

from __future__ import annotations

import base64
import json
import random
import re
import uuid
from pathlib import Path
from typing import Any

import jsonschema

from .http import path_regex
from .jsonnet import is_jsonnet
from .spec import MockError, read_file

METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


def load_spec(path: str | Path) -> dict:
    if is_jsonnet(path):
        try:
            return read_file(Path(path))
        except ValueError as e:
            raise MockError(f"{path}: {e}") from None
    text = Path(path).read_text(encoding="utf-8")
    if str(path).endswith((".yaml", ".yml")):
        import yaml

        return yaml.safe_load(text)
    return json.loads(text)


def _ref(spec: dict, ref: str) -> Any:
    if not ref.startswith("#/"):
        raise MockError(f"only local $ref is supported, got {ref}")
    node: Any = spec
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def _deref(spec: dict, node: Any) -> Any:
    seen = set()
    while isinstance(node, dict) and "$ref" in node and node["$ref"] not in seen:
        seen.add(node["$ref"])
        node = _ref(spec, node["$ref"])
    return node


SKIP = ("nullable", "example", "examples", "xml", "externalDocs", "discriminator")


def to_jsonschema(spec: dict, schema: Any, refs: frozenset = frozenset()) -> Any:
    """Inline $refs (a cycle becomes {}), keep keywords next to a $ref (3.1), and turn 3.0 `nullable` into a
    type list, so plain jsonschema (2020-12) can validate."""
    if isinstance(schema, list):
        return [to_jsonschema(spec, s, refs) for s in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        ref = schema["$ref"]
        if ref in refs:
            return {}
        target = to_jsonschema(spec, _ref(spec, ref), refs | {ref})
        siblings = {k: v for k, v in schema.items() if k not in ("$ref", "nullable") and k not in SKIP}
        combined = {"allOf": [target, to_jsonschema(spec, siblings, refs)]} if siblings else target
        return {"anyOf": [combined, {"type": "null"}]} if schema.get("nullable") else combined
    out: dict = {}
    for k, v in schema.items():
        if k in SKIP:
            continue
        if k == "properties":  # property names are data, not keywords
            out[k] = {name: to_jsonschema(spec, sub, refs) for name, sub in v.items()}
        elif k in ("enum", "const", "default"):  # literal values, not schemas
            out[k] = v
        else:
            out[k] = to_jsonschema(spec, v, refs)
    for bound, ex in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):  # 3.0 boolean form
        if isinstance(out.get(ex), bool):
            if out.pop(ex) and bound in out:
                out[ex] = out.pop(bound)
    write_only = [
        n for n, sub in schema.get("properties", {}).items() if isinstance(sub, dict) and sub.get("writeOnly")
    ]
    if write_only and "required" in out:  # responses never carry writeOnly fields
        out["required"] = [r for r in out["required"] if r not in write_only]
    if schema.get("nullable"):
        if "enum" in out and None not in out["enum"]:
            out["enum"] = [*out["enum"], None]
        t = out.get("type")
        if isinstance(t, str):
            out["type"] = [t, "null"]
        elif "enum" not in out:
            out = {"anyOf": [out, {"type": "null"}]}
    return out


def _num(s: dict, key: str) -> float | None:
    v = s.get(key)
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) else v


def flatten_all_of(s: dict) -> dict:
    """allOf parts (nested too) and the schema's own keywords merged into one schema; properties and required
    are unioned, other keywords taken from the later part."""
    if not isinstance(s, dict) or "allOf" not in s:
        return s
    out: dict = {}
    props: dict = {}
    req: list = []
    for part in [*(flatten_all_of(p) for p in s["allOf"]), {k: v for k, v in s.items() if k != "allOf"}]:
        if not isinstance(part, dict):
            continue
        props.update(part.get("properties", {}))
        req += [r for r in part.get("required", []) if r not in req]
        out.update({k: v for k, v in part.items() if k not in ("properties", "required")})
    if props:
        out["properties"] = props
    if req:
        out["required"] = req
    return out


class Gen:
    """Seeded value generator for the JSON Schema subset OpenAPI documents use."""

    def __init__(self, seed: int = 0):
        self.r = random.Random(seed)

    def __call__(self, s: Any, depth: int = 0) -> Any:
        if not isinstance(s, dict) or depth > 8:
            return None
        if "const" in s:
            return s["const"]
        if "enum" in s:
            return s["enum"][0]
        if "default" in s:
            return s["default"]
        if "allOf" in s:
            return self(flatten_all_of(s), depth + 1)
        for k in ("oneOf", "anyOf"):
            if k in s:
                choices = [c for c in s[k] if c.get("type") != "null"] or s[k]
                return self(choices[0], depth + 1)
        t = s.get("type", "object" if "properties" in s else "string")
        if isinstance(t, list):
            t = next((x for x in t if x != "null"), "null")
        if t == "object":
            props = s.get("properties", {})
            return {k: self(v, depth + 1) for k, v in props.items() if isinstance(v, dict) and not v.get("writeOnly")}
        if t == "array":
            lo_n = s.get("minItems", 0)
            hi_n = s.get("maxItems", max(lo_n, 2))
            n = min(max(lo_n, 1), hi_n)
            return [self(s.get("items", {}), depth + 1) for _ in range(n)]
        if t in ("integer", "number"):
            return self._number(s, t == "integer")
        if t == "boolean":
            return self.r.random() < 0.5
        if t == "null":
            return None
        return self._string(s)

    def _number(self, s: dict, integer: bool) -> float | int:
        lo, hi = _num(s, "minimum"), _num(s, "maximum")
        xlo, xhi = _num(s, "exclusiveMinimum"), _num(s, "exclusiveMaximum")  # 3.1 / 2020-12 numeric form
        step = 1 if integer else 0.01
        if xlo is not None:
            lo = xlo + step
        elif lo is not None and s.get("exclusiveMinimum") is True:  # 3.0 boolean form
            lo += step
        if xhi is not None:
            hi = xhi - step
        elif hi is not None and s.get("exclusiveMaximum") is True:
            hi -= step
        lo = lo if lo is not None else (hi - 100 if hi is not None else 0)
        hi = hi if hi is not None else lo + 100
        if integer:
            import math

            return self.r.randint(math.ceil(lo), math.floor(hi))
        return round(self.r.uniform(lo, hi), 2) if hi - lo >= 0.02 else lo

    def _string(self, s: dict) -> str:
        f = s.get("format")
        if f == "date-time":
            return f"2026-{self.r.randint(1, 12):02d}-{self.r.randint(1, 28):02d}T10:00:00Z"
        if f == "date":
            return f"2026-{self.r.randint(1, 12):02d}-{self.r.randint(1, 28):02d}"
        if f == "uuid":
            return str(uuid.UUID(int=self.r.getrandbits(128), version=4))
        if f == "email":
            return f"user{self.r.randint(1, 999)}@example.com"
        if f in ("uri", "url"):
            return f"https://example.com/{self.r.randint(1, 999)}"
        lo = s.get("minLength", 1)
        hi = s.get("maxLength", max(lo, 12))
        n = min(hi, max(lo, 8))
        return "".join(self.r.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(n))


def json_media(content: dict) -> dict | None:
    """The JSON media type of a content map: application/json (with or without parameters) or */*+json."""
    for mt, media in (content or {}).items():
        base = mt.split(";")[0].strip().lower()
        if base == "application/json" or base.endswith("+json"):
            return dict(media or {})
    return None


def _responses(op: dict) -> dict:
    """Response keys as upper-case strings: YAML reads an unquoted 200 as an int, and ranges are 2XX."""
    return {str(k).upper(): v for k, v in op.get("responses", {}).items()}


def _example(spec: dict, media: dict) -> tuple[bool, Any]:
    if "example" in media:
        return True, media["example"]
    for ex in (media.get("examples") or {}).values():  # externalValue-only examples are skipped
        ex = _deref(spec, ex)
        if isinstance(ex, dict) and "value" in ex:
            return True, ex["value"]
    sch = _deref(spec, media.get("schema", {}))
    if isinstance(sch, dict) and "example" in sch:
        return True, sch["example"]
    if isinstance(sch, dict) and sch.get("examples"):
        return True, sch["examples"][0]
    return False, None


def entries(spec: dict, seed: int = 0) -> list[dict]:
    """One stub per operation: the lowest 2xx response, its example if the spec has one, else generated values."""
    out = []
    for path, item in spec.get("paths", {}).items():
        for method in METHODS:
            op = item.get(method)
            if not op:
                continue
            responses = _responses(op)
            codes = sorted(c for c in responses if re.fullmatch(r"2[0-9][0-9]", c))
            if not codes:
                continue
            code = codes[0]
            resp = _deref(spec, responses[code])
            media = json_media(resp.get("content", {}))
            e: dict = {
                "method": method.upper(),
                "path": path,
                "status": int(code),
                "description": op.get("operationId", f"{method.upper()} {path}"),
            }
            if media is not None:
                found, value = _example(spec, media)
                if not found:
                    gen = Gen(seed + sum(map(ord, method + path)))
                    value = gen(to_jsonschema(spec, media.get("schema", {})))
                e["json"] = value
            out.append(e)
    return out


def contracts(doc: dict, folder: Path) -> list[tuple[dict, list[int]]]:
    """The contracts of a mock document, each with the positions of its `http` stubs: an included stub keeps to
    the contract of its own file."""
    mine = doc.get("openapi")
    of = [e.get("_openapi", mine) for e in doc.get("http", [])]
    names = dict.fromkeys(n for n in (mine, *of) if n)
    return [(load_spec(folder / n), [i for i, o in enumerate(of) if o == n]) for n in names]


def check(spec: dict, http_entries: list[dict]) -> list[str]:
    """Contract check: each entry must hit a documented path+method+status, and its JSON must fit the schema."""
    ops = [(path_regex(p), p, m, item[m]) for p, item in spec.get("paths", {}).items() for m in METHODS if m in item]
    ops.sort(key=lambda o: o[1].count("{"))  # concrete paths win over templates (/users/me before /users/{id})
    problems = []
    for i, e in enumerate(http_entries):
        name = e.get("_src", f"http[{i}]")
        method = e.get("method", "GET").lower()
        hits = [(p, op) for rx, p, m, op in ops if m == method and rx.fullmatch(e["path"])]
        if not hits:
            problems.append(f"{name}: {method.upper()} {e['path']} is not in the contract")
            continue
        p, op = hits[0]
        status = str(e.get("status", 200))
        responses = _responses(op)
        resp = responses.get(status) or responses.get(status[0] + "XX") or responses.get("DEFAULT")
        if resp is None:
            problems.append(f"{name}: status {status} is not documented for {method.upper()} {p}")
            continue
        media = json_media(_deref(spec, resp).get("content", {}))
        if media is None:
            if "json" in e:
                problems.append(f"{name}: {method.upper()} {p} {status} documents no JSON body, the stub sends one")
            continue
        body = e.get("json")
        if "json" not in e:
            raw = e.get("text") if "text" in e else (base64.b64decode(e["body_b64"]) if "body_b64" in e else None)
            if raw is None:
                problems.append(f"{name}: {method.upper()} {p} {status} documents a JSON body, the stub sends none")
                continue
            try:
                body = json.loads(raw)
            except ValueError:
                problems.append(f"{name}: {method.upper()} {p} {status} documents a JSON body, the stub's is not JSON")
                continue
        schema = to_jsonschema(spec, media.get("schema", {}))
        v = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)
        for err in v.iter_errors(body):
            loc = "/".join(map(str, err.absolute_path)) or "(root)"
            problems.append(f"{name}: {method.upper()} {p} {status} at {loc}: {err.message}")
    return problems


def _coerce(value: Any, schema: dict) -> Any:
    """Query values arrive as strings; convert them to the schema's scalar type before validating."""
    t = schema.get("type")
    try:
        if t == "integer":
            return int(value)
        if t == "number":
            return float(value)
        if t == "boolean" and str(value).lower() in ("true", "false"):
            return str(value).lower() == "true"
    except (TypeError, ValueError):
        pass
    return value


def check_request(spec: dict, method: str, path: str, query: dict, body: Any) -> list[str]:
    """Contract check of what the client sent: required query parameters and their schemas, and the JSON body."""
    ops = [(path_regex(p), p, item) for p, item in spec.get("paths", {}).items() if method.lower() in item]
    ops.sort(key=lambda o: o[1].count("{"))
    hit = next(((p, item) for rx, p, item in ops if rx.fullmatch(path)), None)
    if hit is None:
        return []  # the stub's own check reports undocumented paths
    p, item = hit
    op = item[method.lower()]
    problems = []
    fmt = jsonschema.Draft202012Validator.FORMAT_CHECKER
    for param in [_deref(spec, x) for x in item.get("parameters", []) + op.get("parameters", [])]:
        if param.get("in") != "query":
            continue
        name = param["name"]
        if name not in query:
            if param.get("required"):
                problems.append(f"query parameter {name!r} is required")
            continue
        schema = to_jsonschema(spec, param.get("schema", {}))
        for err in jsonschema.Draft202012Validator(schema, format_checker=fmt).iter_errors(
            _coerce(query[name], schema)
        ):
            problems.append(f"query {name}: {err.message}")
    rb = _deref(spec, op.get("requestBody", {}))
    media = json_media(rb.get("content", {}))
    if rb.get("required") and body is None:
        problems.append("request body is required")
    elif media is not None and body is not None:
        schema = to_jsonschema(spec, media.get("schema", {}))
        for err in jsonschema.Draft202012Validator(schema, format_checker=fmt).iter_errors(body):
            loc = "/".join(map(str, err.absolute_path)) or "(root)"
            problems.append(f"body at {loc}: {err.message}")
    return problems


def schema_at(spec: dict, pointer: str) -> dict:
    """`#/components/schemas/Item` -> a self-contained JSON Schema."""
    return dict(to_jsonschema(spec, _ref(spec, pointer)))
