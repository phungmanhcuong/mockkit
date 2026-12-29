# A Python test with a JSON mock file

The test is Python and stays short. Everything the code under test talks to (AWS, web APIs) is answered from a JSON
file. You write three things: the code, the test, and the file.

| Part | What it holds |
|---|---|
| The code under test | Your function. It calls boto3, `requests` or any web client as it always does |
| The Python test | The call, and what it returns (`assert order_shipper.ship("o-1") == "queued"`) |
| The JSON mock file | For each call the code makes: what it must send (`match`) and what comes back (`response`, or `error`) |

If you want the input and the expected output in JSON too, with no Python at all, see
[tests written in JSON](cases.md).

## The example

The code under test reads an order from DynamoDB, asks a shipping API for a label and queues the order on SQS:

<!-- file: examples/pyjson/order_shipper.py -->
```python
"""The code under test: reads an order, asks the shipping API for a label, queues the order."""

import json
import os

import boto3
import requests

QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/ship"


def ship(order_id: str) -> str:
    item = boto3.client("dynamodb").get_item(TableName="orders", Key={"pk": {"S": order_id}}).get("Item")
    if item is None:
        raise KeyError(f"no order {order_id}")
    if item["status"]["S"] != "paid":
        return "skipped"
    reply = requests.post(os.environ["SHIPPING_URL"] + "/v1/labels", json={"order": order_id}, timeout=5)
    label = reply.json()["label"]
    boto3.client("sqs").send_message(QueueUrl=QUEUE, MessageBody=json.dumps({"id": order_id, "label": label}))
    return "queued"
```

Four tests. The marker `@pytest.mark.mockkit` turns the mocks on; with no file named, the file is found by the test's
name ([how](auto.md#1-the-mock-file-is-found-by-the-tests-name)). The last test names its file:

<!-- file: examples/pyjson/test_order_shipper.py -->
```python
import order_shipper
import pytest


@pytest.mark.mockkit
def test_paid_order_is_queued():
    assert order_shipper.ship("o-1") == "queued"


@pytest.mark.mockkit
def test_unpaid_order_is_skipped():
    assert order_shipper.ship("o-2") == "skipped"


@pytest.mark.mockkit
def test_a_throttled_read_is_retried():
    assert order_shipper.ship("o-2") == "skipped"


@pytest.mark.mockkit("mocks/missing.json")
def test_a_missing_order_raises():
    with pytest.raises(KeyError, match="o-9"):
        order_shipper.ship("o-9")
```

A `conftest.py` gives every test a Region and fake keys, so a real AWS account is never reached:

<!-- file: examples/pyjson/conftest.py -->
```python
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture(autouse=True)
def fake_aws(monkeypatch):
    """A Region and fake credentials: the mocks answer, so no real account is ever reached."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
```

## The JSON mock file

`mocks/test_order_shipper/test_paid_order_is_queued.json`. Read it as a list of calls the test expects:

<!-- file: examples/pyjson/mocks/test_order_shipper/test_paid_order_is_queued.json -->
```json
{
  "description": "A paid order: read it, get a label from the shipping API, queue it. Each stub's `match` is what the code must send; `response` is what comes back.",
  "env": {
    "SHIPPING_URL": "{url}"
  },
  "aws": [
    {
      "service": "dynamodb",
      "operation": "GetItem",
      "plain": true,
      "match": {
        "TableName": "orders",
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
            "label": "LBL-1"
          }
        }
      },
      "response": {
        "MessageId": "m-1"
      }
    }
  ],
  "http": [
    {
      "method": "POST",
      "path": "/v1/labels",
      "match": {
        "json": {
          "order": "o-1"
        }
      },
      "json": {
        "label": "LBL-1"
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

- **`aws`**: one stub per AWS call. `service` and `operation` name it; `match` is what the code must send (a part of the
  request is enough: `"Key": {"pk": "o-1"}`); `response` is what AWS answers. `"plain": true` lets you write DynamoDB items as
  plain JSON. The `$json` operator matches a string that holds JSON, such as an SQS message body.
- **`http`**: one stub per web call: `method`, `path`, `match` (`json`, `headers`, `query`), the answer as `json` and `status`.
- **`env`**: environment variables for the test. `"{url}"` is the address of mockkit's own HTTP server, so the code under
  test sends its web calls there.
- **`expect`**: checked at the end: how many times each call happened (`0` means never). `resources` (tables, queues,
  buckets kept in moto) is the other section for reading back what the code wrote ([auto setup](auto.md#3-the-mock-file-sets-the-test-up-and-checks-it-at-the-end)).
- The answers are checked when the file loads: a field the service does not have, a wrong type, an unknown operation or
  error code, or a value outside the model's list is an error before the test starts.

## Errors and retries in JSON

An answer can be an error, and `times` says how often a stub answers. The first stub below answers once with a
throttling error; boto3 retries, and the second stub answers:

<!-- file: examples/pyjson/mocks/test_order_shipper/test_a_throttled_read_is_retried.json -->
```json
{
  "description": "DynamoDB throttles the first read; boto3 retries and gets the order. `times: 1` makes the error answer once.",
  "aws": [
    {
      "service": "dynamodb",
      "operation": "GetItem",
      "times": 1,
      "error": {
        "code": "ProvisionedThroughputExceededException",
        "message": "Rate exceeded"
      }
    },
    {
      "service": "dynamodb",
      "operation": "GetItem",
      "plain": true,
      "match": {
        "TableName": "orders",
        "Key": {
          "pk": "o-2"
        }
      },
      "response": {
        "Item": {
          "pk": "o-2",
          "status": "new"
        }
      }
    }
  ]
}
```

Other things the same way: `"times": 1` then a different stub for page 2 of a result, `"status": 503` on an `http` stub,
`"lenient": true` for a stub a test may leave unused.
The full list of keys is in the [reference](reference.md).

## A job that takes time

For code that starts a Step Functions execution or a Textract job and polls until it is done, `mockkit.jobs` makes the
stubs. The `mockkit` fixture takes them before the call:

```python
from mockkit import jobs


@pytest.mark.mockkit
def test_the_report_is_read_when_the_scan_is_done(mockkit):
    lines = [{"BlockType": "LINE", "Id": "1", "Text": "Total 7"}]
    scan = {"DocumentLocation": {"S3Object": {"Name": "scan.pdf"}}}
    mockkit.load_doc({"aws": jobs.textract_job("detection", ("IN_PROGRESS", "SUCCEEDED"), blocks=lines, match=scan)})
    assert scanner.read("scan.pdf") == ["Total 7"]
```

Two jobs in one test, pages, tokens and Express executions: [reference](reference.md#long-jobs-mockkitjobs).

## What a failure says

Each of these was produced by changing the example's files one way and running it:

| You change | The test fails with |
|---|---|
| The code asks for another order than the stub's `match` | `match.Key.pk.S: stub wants 'o-3', request has 'o-2'` (under `no stub for dynamodb.GetItem`) |
| A stub the code never uses is added | `unused stub test_unpaid_order_is_skipped.json#aws[1]` |
| `expect` wants 2 reads and the code made 1 | `expect.calls: dynamodb.GetItem: wanted exactly 2 calls, got 1 (#1)` |
| The file named in the marker is missing | `mock file ...missing.json: [Errno 2] No such file or directory` |

## Making the file

- By hand, as above. Start from a case in [examples/howto/mocks](../examples/howto/mocks).
- `pytest --mockkit-fill` runs the test and writes a stub with `$todo` for each call no stub answered; you fill in the
  answers ([setting up a test quickly](setup.md)).
- `pytest --mockkit-record` calls real AWS in a sandbox account once and saves the answers
  ([recording](recording.md)). It is refused when `CI` is set.

## Which file does a test use?

| You write | The file |
|---|---|
| `@pytest.mark.mockkit` | `mocks/<test file>/<test name>.json` next to the test file |
| `@pytest.mark.mockkit("mocks/shared.json")` | that file, relative to the test file |
| the marker on a class or a module (`pytestmark`) | the same file or files for every test in it; a test's own marker wins |
| `mockkit_auto = true` in `pytest.ini` | every test has the mocks on, marker or not |
| `@pytest.mark.no_mockkit` | no mocks for this test |
