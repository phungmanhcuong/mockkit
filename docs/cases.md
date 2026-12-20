# Tests written in JSON

A test can be a JSON file: the function to call, its **input**, the **output** it must give, and a **mock file** for what
the code calls on AWS or on a web API. No Python test function is needed. Name the file `something.cases.json`; the
pytest plugin collects every case in it as a test (`pytest -k "paid order"` selects by case name).

## The code under test

<!-- file: examples/cases/orders.py -->
```python
"""A small service for the JSON-cases example: ships a paid order and queues it."""

import json
import os

import boto3


def ship(order_id: str, priority: str = "normal") -> dict:
    orders = boto3.client("dynamodb")
    item = orders.get_item(TableName=os.environ.get("ORDERS_TABLE", "orders"), Key={"pk": {"S": order_id}}).get("Item")
    if item is None:
        raise KeyError(f"no order {order_id}")
    if item["status"]["S"] != "paid":
        return {"order": order_id, "result": "skipped"}
    boto3.client("sqs").send_message(
        QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/ship",
        MessageBody=json.dumps({"id": order_id, "priority": priority}),
    )
    return {"order": order_id, "result": "queued", "priority": priority}


def handler(event, context):
    """A Lambda handler: ships the order named in the event."""
    out = ship(event["order"], event.get("priority", "normal"))
    return {"statusCode": 200, "body": json.dumps(out), "function": context.function_name}
```

## The cases file

<!-- file: examples/cases/ship.cases.json -->
```json
{
  "call": "orders:ship",
  "path": [
    "."
  ],
  "cases": [
    {
      "name": "a paid order is queued",
      "input": [
        "o-1"
      ],
      "mocks": "mocks/paid.json",
      "output": {
        "order": "o-1",
        "result": "queued",
        "priority": "normal"
      }
    },
    {
      "name": "arguments and keyword arguments",
      "input": {
        "args": [
          "o-5"
        ],
        "kwargs": {
          "priority": "high"
        }
      },
      "mocks": "mocks/priority.json",
      "output": {
        "order": "o-5",
        "result": "queued",
        "priority": "high"
      }
    },
    {
      "name": "an unpaid order is skipped (input from a file)",
      "input_file": "in/o-2.json",
      "mocks": "mocks/unpaid.json",
      "output": {
        "order": "o-2",
        "result": "skipped"
      }
    },
    {
      "name": "a missing order is an error",
      "input": [
        "o-9"
      ],
      "mocks": "mocks/missing.json",
      "raises": {
        "type": "KeyError",
        "match": "o-9"
      }
    },
    {
      "name": "a Lambda handler (expected output from a file)",
      "lambda": "orders:handler",
      "event": {
        "order": "o-3"
      },
      "mocks": "mocks/handler.json",
      "output_file": "out/handler.json"
    }
  ]
}
```

## The mock file of one case

The mock file is the same file you would put on a Python test (see [getting started](getting-started.md)): `aws` and
`http` stubs, `env`, `resources` and `expect` ([auto setup](auto.md#3-the-mock-file-sets-the-test-up-and-checks-it-at-the-end)).
`expect` runs at the end of the case, and a stub nobody used or a call no stub answered fails the case.

<!-- file: examples/cases/mocks/paid.json -->
```json
{
  "aws": [
    {
      "service": "dynamodb",
      "operation": "GetItem",
      "plain": true,
      "match": {
        "Key": {
          "pk": "o-1"
        }
      },
      "response": {
        "Item": {
          "pk": "o-1",
          "status": "paid"
        }
      }
    },
    {
      "service": "sqs",
      "operation": "SendMessage",
      "match": {
        "MessageBody": {
          "$json": {
            "id": "o-1",
            "priority": "normal"
          }
        }
      },
      "response": {
        "MessageId": "m-1"
      }
    }
  ],
  "expect": {
    "calls": {
      "dynamodb.GetItem": 1,
      "sqs.SendMessage": 1
    }
  }
}
```

## The keys

| Key | Where | Meaning |
|---|---|---|
| `call` | file or case | `module:function`. A case's own `call` or `lambda` replaces the file's |
| `lambda` | file or case | `module:handler`: the case gives an `event`, and the handler gets a context (`function_name`, `aws_request_id`, `get_remaining_time_in_millis()`, ...) |
| `path` | file | Folders, relative to the file, put on `sys.path` while its cases run |
| `name` | case | Required, unique in the file; it is the test's name |
| `input` | case | A list is the positional arguments. An object with only `args` and `kwargs` gives both. Any other object is the keyword arguments |
| `input_file` | case | A JSON file with the input, in the same forms |
| `event`, `event_file`, `context` | Lambda case | The event (inline or from a file), and context fields to set (`function_name`, `timeout`, anything else) |
| `output` | case | The value the function must return, compared exactly: no extra keys, same list length, `true` is not `1` |
| `output_file` | case | The same, read from a JSON file |
| `raises` | case | `{"type": "KeyError", "match": "regex"}` instead of `output`: the function must raise it (the type is matched by name, also on a parent class) |
| `partial` | case | `true`: extra keys in returned objects are fine |
| `mocks` | case | The mock file, relative to the cases file. No `mocks`: any AWS call fails the case |

Exactly one of `output`, `output_file`, `raises` per case. A case with none of them is an error, not a pass.

## Operators in `output`

The match language of the mock files works anywhere in the expected output, so ids and times need no exact value:
`{"$regex": "^2026-"}` (a string), `{"$json": {...}}` (a string that holds JSON, matched as JSON),
`{"$unordered": [...]}` (a list, any order), and `{"$exists": false}` as the value of a key that must be absent.

## What fails, and what it says

A failing case prints its name, the input, the first difference with its path, then the expected and the actual value:

```
ship.cases.json: case 'a paid order is queued'
  input: {"args": ["o-1"], "kwargs": {}}
  output.result: expected "queued", got "skipped"
  expected: {...}
  actual:   {...}
```

A mistake in the file (unknown key, missing file, two outputs, a duplicate name, a bad `call`) is a collection error with
the reason, before any case runs. Editors can complete and check the file: `mockkit schema --cases > cases.schema.json`
and point `$schema` at it.

Not in cases files: `--mockkit-fill` and `--mockkit-record` (write the mock file by hand or with a Python test first),
async functions, and calls to your own HTTP server (a case calls a function; an `http` stub still answers what that
function sends out).
