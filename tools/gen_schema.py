"""Write src/mockkit/schema/mock-file.schema.json from the keys mockkit accepts.
Run: uv run python tools/gen_schema.py"""

import json
from pathlib import Path

from mockkit.spec import AWS_KEYS, FAULTS, HTTP_KEYS

S, OBJ = {"type": "string"}, {"type": "object"}
COMMON = {
    "description": S,
    "times": {"type": "integer", "minimum": 1, "description": "Serve at most this many times"},
    "lenient": {"type": "boolean", "description": "Not using this stub is fine (times still applies)"},
    "name": {**S, "minLength": 1, "description": "Unique name, shown in messages and usable in verify(stub=...)"},
    "response_file": S,
    "merge": OBJ,
    "remember": {
        "type": "object",
        "additionalProperties": S,
        "description": "Name -> path in the request; later stubs use ${name}",
    },
    "match": {"type": "object", "description": "Partial match; $regex, $exists, $json, $unordered, ${name}"},
}
ERROR = {
    "type": "object",
    "required": ["code"],
    "additionalProperties": False,
    "properties": {
        "code": S,
        "message": S,
        "status": {"type": "integer", "minimum": 300},
        "extra": OBJ,
        "unmodeled": {"type": "boolean"},
    },
}
AWS = {
    **COMMON,
    "service": {**S, "description": "boto3 service name, e.g. dynamodb"},
    "operation": {**S, "description": "API operation, e.g. GetItem"},
    "response": OBJ,
    "plain": {"type": "boolean", "description": "DynamoDB values as plain JSON"},
    "from_document": S,
    "features": {"type": "array", "items": S},
    "error": ERROR,
}
HTTP = {
    **COMMON,
    "method": {"enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"], "default": "GET"},
    "path": {**S, "description": "/users/{id}"},
    "status": {"type": "integer", "default": 200},
    "json": {},
    "text": S,
    "body_b64": S,
    "headers": OBJ,
    "delay": {"type": "number"},
    "fault": {"enum": sorted(FAULTS)},
    "template": {"type": "boolean"},
}
assert set(AWS) == AWS_KEYS and set(HTTP) == HTTP_KEYS, "a key is missing here"


def entries(props: dict, required: list[str]) -> dict:
    item = {
        "type": "object",
        "required": required,
        "additionalProperties": False,
        "properties": dict(sorted(props.items())),
    }
    return {"type": "array", "items": item}


DOC = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "mockkit mock file",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "$schema": S,
        "description": S,
        "openapi": S,
        "aws": entries(AWS, ["service", "operation"]),
        "http": entries(HTTP, ["path"]),
    },
}
out = Path(__file__).resolve().parent.parent / "src/mockkit/schema/mock-file.schema.json"
out.write_text(json.dumps(DOC, indent=2) + "\n")
