"""OpenAPI 3.0/3.1 -> HTTP stub entries (examples first, else seeded values from the schema), and a contract check
that every hand-written or generated JSON response fits the documented schema."""

from __future__ import annotations

import copy
import json
import random
import uuid
from pathlib import Path
from typing import Any

import jsonschema

from .http import path_regex
from .spec import MockError

METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


def load_spec(path: str | Path) -> dict:
    text = Path(path).read_text()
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
    while isinstance(node, dict) and "$ref" in node:
        node = _ref(spec, node["$ref"])
    return node


def to_jsonschema(spec: dict, schema: Any, depth: int = 0) -> Any:
    """Inline $refs and turn 3.0 `nullable` into a type list, so plain jsonschema (2020-12) can validate."""
    if depth > 30:
        return {}
    if isinstance(schema, list):
        return [to_jsonschema(spec, s, depth + 1) for s in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        return to_jsonschema(spec, _ref(spec, schema["$ref"]), depth + 1)
    out = {
        k: to_jsonschema(spec, v, depth + 1)
        for k, v in schema.items()
        if k not in ("nullable", "example", "examples", "xml", "externalDocs", "discriminator")
    }
    if schema.get("nullable"):
        t = out.get("type")
        if isinstance(t, str):
            out["type"] = [t, "null"]
        elif "enum" in out:
            out["enum"] = [*out["enum"], None]
        else:
            out = {"anyOf": [out, {"type": "null"}]}
    if "properties" in out:  # properties named like keywords stay as they are
        out["properties"] = {k: to_jsonschema(spec, v, depth + 1) for k, v in schema["properties"].items()}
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
            merged: dict = {"type": "object", "properties": {}, "required": []}
            for part in s["allOf"]:
                merged["properties"].update(part.get("properties", {}))
                merged["required"] += part.get("required", [])
                if "type" in part:
                    merged["type"] = part["type"]
            return self(merged, depth + 1)
        for k in ("oneOf", "anyOf"):
            if k in s:
                choices = [c for c in s[k] if c.get("type") != "null"] or s[k]
                return self(choices[0], depth + 1)
        t = s.get("type", "object" if "properties" in s else "string")
        if isinstance(t, list):
            t = next((x for x in t if x != "null"), "null")
        if t == "object":
            props = s.get("properties", {})
            return {k: self(v, depth + 1) for k, v in props.items() if not v.get("writeOnly")}
        if t == "array":
            n = max(s.get("minItems", 1), min(s.get("maxItems", 2), 2))
            return [self(s.get("items", {}), depth + 1) for _ in range(n)]
        if t == "integer":
            lo = s.get("minimum", 0) + (1 if s.get("exclusiveMinimum") is True else 0)
            if isinstance(s.get("exclusiveMinimum"), (int, float)) and s["exclusiveMinimum"] is not True:
                lo = int(s["exclusiveMinimum"]) + 1
            hi = s.get("maximum", lo + 100)
            return self.r.randint(int(lo), int(hi))
        if t == "number":
            lo, hi = s.get("minimum", 0), s.get("maximum", 1000)
            return round(self.r.uniform(lo, hi), 2)
        if t == "boolean":
            return self.r.random() < 0.5
        if t == "null":
            return None
        return self._string(s)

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
        lo, hi = s.get("minLength", 1), s.get("maxLength", 12)
        word = "".join(self.r.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(max(lo, min(hi, 8))))
        return word[:hi]


def _example(spec: dict, media: dict) -> tuple[bool, Any]:
    if "example" in media:
        return True, media["example"]
    if media.get("examples"):
        first = _deref(spec, next(iter(media["examples"].values())))
        return True, first.get("value")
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
            codes = sorted(c for c in op.get("responses", {}) if str(c).startswith("2"))
            if not codes:
                continue
            code = codes[0]
            resp = _deref(spec, op["responses"][code])
            media = resp.get("content", {}).get("application/json")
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


def check(spec: dict, http_entries: list[dict]) -> list[str]:
    """Contract check: each entry must hit a documented path+method+status, and its JSON must fit the schema."""
    ops = [(path_regex(p), p, m, item[m]) for p, item in spec.get("paths", {}).items() for m in METHODS if m in item]
    problems = []
    for i, e in enumerate(http_entries):
        name = e.get("_src", f"http[{i}]")
        method = e.get("method", "GET").lower()
        hits = [(p, op) for rx, p, m, op in ops if m == method and rx.match(e["path"])]
        if not hits:
            problems.append(f"{name}: {method.upper()} {e['path']} is not in the contract")
            continue
        p, op = hits[0]
        status = str(e.get("status", 200))
        responses = op.get("responses", {})
        resp = responses.get(status) or responses.get(status[0] + "XX") or responses.get("default")
        if resp is None:
            problems.append(f"{name}: status {status} is not documented for {method.upper()} {p}")
            continue
        media = _deref(spec, resp).get("content", {}).get("application/json")
        if media is None or "json" not in e:
            continue
        schema = to_jsonschema(spec, media.get("schema", {}))
        v = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)
        for err in v.iter_errors(e["json"]):
            loc = "/".join(map(str, err.absolute_path)) or "(root)"
            problems.append(f"{name}: {method.upper()} {p} {status} at {loc}: {err.message}")
    return problems


def schema_at(spec: dict, pointer: str) -> dict:
    """`#/components/schemas/Item` -> a self-contained JSON Schema."""
    return copy.deepcopy(to_jsonschema(spec, _ref(spec, pointer)))
