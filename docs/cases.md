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
| `output` | case | The value the function must return, compared exactly: no extra keys, same list length, `true` is not `1`. Numbers compare by value: `1` equals `1.0` |
| `output_file` | case | The same, read from a JSON file |
| `raises` | case | `{"type": "KeyError", "match": "regex"}` instead of `output`: the function must raise it ([errors](#an-expected-error)) |
| `partial` | case | `true`: extra keys in returned objects are fine, at every level and inside `$json` and `$unordered`. An `output` of `{}` with `partial` is refused: any object passes it |
| `mocks` | case | The mock file, relative to the cases file. No `mocks`: any AWS call fails the case |

Exactly one of `output`, `output_file`, `raises` per case. A case with none of them is an error, not a pass.

## Operators in `output`

The operators of the mock files work anywhere in the expected output, so ids and times need no exact value:

| Operator | The returned value must be |
|---|---|
| `{"$regex": "^2026-"}` | text in which the pattern is found, anywhere unless you write `^` and `$` ([details](reference.md#matching)) |
| `{"$json": {...}}` | text that holds this JSON, exactly. An object that is not text fails |
| `{"$unordered": [...]}` | a list with exactly these items, in any order |
| `{"$exists": false}` | absent (as the value of a key). `true`: there, whatever its value, also `null` |

In a stub's `match`, `$json` and `$unordered` allow extra keys, because a stub matches a part of the request. In `output`
they do not, unless the case says `"partial": true`.

## An expected error

| You write | It passes for |
|---|---|
| `"type": "KeyError"` | an error whose class, or a parent class, has this name |
| `"type": "botocore.exceptions.ClientError"` | the same, and the class must come from this module |
| `"type": "ClientError", "match": "\\(ThrottlingException\\)"` | an AWS error with this code: botocore puts the code in the message, in brackets |
| `"type": "ConditionalCheckFailedException"` | an AWS error that has its own class in boto3 |

`match` is searched anywhere in the message. `Exception`, `BaseException` and `object` need a `match`, because any error,
also a bug, would pass. A `TypeError` because the `input` does not fit the function's parameters (a misspelled key) fails
the case as an input mistake; it never counts as the expected error.

## Cases from a loop

A file named `something.cases.jsonnet` is evaluated first, so a loop can write the cases, for example the day before, on
and after each limit. See [mock files in Jsonnet](jsonnet.md).

## How often a call may happen

A stub answers every call that matches it, so a function that sends a message three times passes with one stub. Say how
often in the mock file: `"expect": {"calls": {"sqs.SendMessage": 1}}` is exact, and `"times": 1` on the stub makes a
second call fail.

## What fails, and what it says

A failing case prints its name, the input, the first difference with its path, then the expected and the actual value:

```
ship.cases.json: case 'a paid order is queued'
  input: {"args": ["o-1"], "kwargs": {}}
  output.result: expected "queued", got "skipped"
  expected: {...}
  actual:   {...}
```

A mistake in the file (unknown key, a key given twice, missing file, two outputs, a duplicate name, a bad `call`, an
operator that cannot check anything such as `"$exists": "false"`) is a collection error with the reason, before any case
runs. Editors can complete and check the file: `mockkit schema --cases > cases.schema.json`
and point `$schema` at it.

An `async def` function is awaited, and its result is the output.

Not in cases files: `--mockkit-fill` and `--mockkit-record` (write the mock file by hand or with a Python test first),
and calls to your own HTTP server (a case calls a function; an `http` stub still answers what that
function sends out).
