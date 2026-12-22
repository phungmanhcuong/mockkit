"""Write src/mockkit/schema/mock-file.schema.json from the keys mockkit accepts.
Run: uv run python tools/gen_schema.py"""

import json
from pathlib import Path

from mockkit.mysql import FAULTS as MYSQL_FAULTS
from mockkit.mysql import MYSQL_KEYS, PLUGINS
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
MYSQL = {
    **{k: v for k, v in COMMON.items() if k in ("description", "times", "lenient", "name", "match")},
    "sql": {**S, "description": "The statement, whitespace and a final ; ignored (? for a prepared statement)"},
    "sql_regex": {**S, "description": "re.search on the statement"},
    "columns": {"type": "array", "items": {"anyOf": [S, OBJ]}},
    "rows": {"type": "array", "items": {"type": ["array", "object"]}},
    "affected_rows": {"type": "integer", "minimum": 0},
    "last_insert_id": {"type": "integer", "minimum": 0},
    "warnings": {"type": "integer", "minimum": 0},
    "error": {
        "type": "object",
        "required": ["code"],
        "properties": {"code": {"type": "integer"}, "state": S, "message": S},
    },
    "delay": {"type": "number"},
    "fault": {
        "enum": sorted(MYSQL_FAULTS),
        "description": "The connection breaks instead of the answer, or in the middle of it with after_rows",
    },
    "after_rows": {
        "type": "integer",
        "minimum": 0,
        "description": "With fault: break the connection after this many rows",
    },
    "connect": {
        "const": True,
        "description": "The stub answers a login instead of a statement: with error, fault or delay",
    },
    "data_api": {"type": "boolean", "description": "Also answer rds-data ExecuteStatement with the same rows"},
}
MYSQL_SERVER = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "version": S,
        "flavor": {"enum": ["mysql", "rds", "aurora"]},
        "instance_id": S,
        "role": {"enum": ["writer", "reader"]},
        "reader_instance_id": {
            **S,
            "description": "@@aurora_server_id of the reader endpoint ({mysql_reader_port})",
        },
        "open_transactions": {
            "enum": ["note", "fail", "ignore"],
            "description": "A missing commit: note (the default) lists it at the end of the run, fail fails the test, "
            "ignore says nothing",
        },
        "require_tls": {"type": "boolean"},
        "default_plugin": {"enum": list(PLUGINS[:2])},
        "users": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"password": {"type": ["string", "object"]}, "plugin": {"enum": list(PLUGINS)}},
            },
        },
    },
}
assert set(AWS) == AWS_KEYS and set(HTTP) == HTTP_KEYS and set(MYSQL) == MYSQL_KEYS, "a key is missing here"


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
        "mysql": entries(MYSQL, []),
        "mysql_server": MYSQL_SERVER,
    },
}
out = Path(__file__).resolve().parent.parent / "src/mockkit/schema/mock-file.schema.json"
out.write_text(json.dumps(DOC, indent=2) + "\n")
