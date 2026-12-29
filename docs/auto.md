# The start and the end of a test, done for you

A test has three parts: set things up, call your code, check what happened. With mockkit 0.7 the first and the
last part can live in the test's mock file. The test itself keeps only the call and its result:

<!-- file: examples/auto/test_orders.py -->
```python
import orders


def test_ship():
    assert orders.ship("o-1") == "queued"


def test_unpaid_order_is_skipped():
    assert orders.ship("o-2") == "skipped"
```

`orders.ship` ([examples/auto/orders.py](../examples/auto/orders.py)) reads the order from a DynamoDB table. If
it is paid, it reads a label from S3, sends a message to an SQS queue and sets the order's status to `shipping`.

There is no marker, no file name, no `import pytest`, and no line that creates a table or reads a queue. This page
shows the three things that make it work:

1. [The mock file is found by the test's name](#1-the-mock-file-is-found-by-the-tests-name).
2. [One setting turns the mocks on for every test](#2-one-setting-turns-the-mocks-on-for-every-test).
3. [The mock file sets the test up and checks it at the end](#3-the-mock-file-sets-the-test-up-and-checks-it-at-the-end).

You can use each one without the others.

To try it:

```bash
git clone https://github.com/phungmanhcuong/mockkit
cd mockkit/examples/auto      # run pytest inside this folder, so that its pytest.ini is used
pip install "../..[moto]"     # mockkit from the clone, with moto
pytest
```

moto is a library that imitates AWS services in memory, so a table or a queue keeps what your code puts into it.

## 1. The mock file is found by the test's name

The marker is `@pytest.mark.mockkit(...)`, the line that turns the mocks on for a test. When it names no file,
mockkit looks next to the test file:

```text
test_orders.py
mocks/
  test_orders/                          <- the test file's name
    test_ship.json                      <- the test's name
    test_unpaid_order_is_skipped.json
```

| Test | Its file |
|---|---|
| `def test_ship()` in `test_orders.py` | `mocks/test_orders/test_ship.json` |
| `def test_ship(self)` in `class TestOrders` | `mocks/test_orders/TestOrders__test_ship.json` |
| `test_ship[o-1]`, `test_ship[o-7]` (a parametrized test) | `mocks/test_orders/test_ship.json` for all its parameter sets |

- One file for all parameter sets fits only when they make the same calls and end the same way: a stub that a
  test does not use fails it at the end. If the parameter sets differ, write separate tests.
- A file you name in the marker is used instead: `@pytest.mark.mockkit("mocks/shared.json")`. The path is
  relative to the test file.
- `pytest --mockkit-fill` creates the file in this place and writes the stubs into it. If your code reads
  environment variables, create the file first with only its `env` section, or the code stops before its first call
  ([setting up a test quickly](setup.md)). A stub is a saved answer for a call your code makes; it answers every call that matches it.
- The folder name `mocks` can be changed with `mockkit_mocks_dir` in `pytest.ini`.

> [!WARNING]
> A file with a misspelled name would never be used, and the test would run without its stubs and checks. So
> mockkit refuses it: a JSON file in `mocks/test_orders/` that no test in `test_orders.py` uses is an error. The
> message lists the names it expected. The check is skipped when you run only some of the tests (`-k`, `-m`, or a
> test id). A file that a mock file uses as bucket content (`{"$file": "payload.json"}`) or as an answer (`response_file`, `body_file`) is not counted.

## 2. One setting turns the mocks on for every test

<!-- file: examples/auto/pytest.ini -->
```ini
[pytest]
mockkit_offline = true
mockkit_auto = true
```

The same two settings can go under `[tool.pytest.ini_options]` in `pyproject.toml`. A project uses one of the
two files: when `pytest.ini` exists, pytest does not read the settings in `pyproject.toml`.

The first line is not new: `mockkit_offline` gives every test fake AWS keys and a region (`us-east-1`, if none is set), and refuses any real
AWS call ([setup](setup.md#1-one-setting-instead-of-a-setup-file)). Only `--mockkit-record`, which records
real answers, turns it off for that run. The second line is the new one. With
`mockkit_auto = true` every test runs with the mocks on, marker or not.

- A test that has a file uses it.
- A test that has no file has no stubs. If its code calls AWS, the call fails with "no stub for ...". A test
  that calls nothing is not affected.

To leave one test without the mocks, mark it `@pytest.mark.no_mockkit` (it also works on a class, or for a whole
file with `pytestmark = pytest.mark.no_mockkit`). This is for a test that brings its own mocks, such as moto's
`mock_aws` or a fake endpoint on your machine. When `mockkit` and `no_mockkit` both apply to a test, the
nearer one wins: the test's own marker over its class's, and the class's over the file's. `mockkit_offline` still refuses real AWS calls for it, because that setting is for the whole run. To run tests
against real AWS, start a separate run with both settings off: `pytest -o mockkit_offline=false -o mockkit_auto=false`.

Without `mockkit_auto`, put `@pytest.mark.mockkit` on the tests that need mocks. The file is found the same way.

## 3. The mock file sets the test up and checks it at the end

A mock file can hold three more sections next to `aws` and `http`, the lists of stubs for AWS calls and for web
API calls ([getting started](getting-started.md)):

| Section | When | What it does |
|---|---|---|
| `env` | start | Sets environment variables for the test |
| `resources` | start | Makes tables, queues, topics and buckets in [moto](flows.md#moto), with their first content, and the subscriptions, rules and notifications between them |
| `expect` | end | Checks what the queues, tables and buckets hold, and how often calls happened |

<!-- file: examples/auto/mocks/test_orders/test_ship.json -->
```json
{
  "env": {"ORDERS_TABLE": "orders", "LABELS_BUCKET": "labels", "SHIP_QUEUE": "{queue.ship}"},
  "resources": {
    "tables": {"orders": [{"pk": "o-1", "status": "paid"}]},
    "queues": ["ship"],
    "buckets": {"labels": {"o-1.txt": "LBL-1"}}
  },
  "expect": {
    "queues": {"ship": [{"id": "o-1", "label": "LBL-1"}]},
    "tables": {"orders": [{"pk": "o-1", "status": "shipping"}]}
  }
}
```

A file can hold stubs and `resources` together. A stub is asked first; moto answers a call that no stub
matches, for the services it runs. Use `resources` when your code reads back what it wrote, and stubs when one
answer per call is enough.

`resources` needs moto: install `"mockkit[moto]"`. moto needs a region: `mockkit_offline` sets one, and without
that setting put `"AWS_DEFAULT_REGION"` into `env`. You do not have to write `moto=[...]`; the file names the
services by what it declares.

### `env`

| You write | The test gets |
|---|---|
| `"TABLE": "orders"` | `orders` |
| `"PAY_URL": "{url}"` | The address of mockkit's HTTP server |
| `"SHIP_QUEUE": "{queue.ship}"` | The URL of the queue `ship` from `resources` |
| `"NEWS": "{topic.news}"` | The ARN of the topic `news` from `resources` |

- `env=` on the marker wins over the file, and can use the same `{...}` names.
- A `{queue...}` or `{topic...}` name that `resources` does not have is an error. Other braces are kept as they
  are, so a value may hold JSON.
- The old values come back after the test.
- `env` and `resources` are ready before the test's own fixtures run, so a fixture can use them. A fixture with
  module or session scope runs earlier and does not see them.
- The values are set when the test starts. Code that reads a variable at the top of a module, when the file is
  imported, does not see them: see [setting up a test quickly](setup.md#2-write-the-test).

### `include`

What many tests need can live in one file. A test's own file names it and says only what is different:

```json
{
  "include": "../shared/shop.json",
  "resources": {"tables": {"orders": [{"pk": "o-1", "status": "NEW"}]}}
}
```

| Part | Of the file and what it includes |
|---|---|
| `env`, `expect`, each part of `resources` | Both; for a name both have (a variable, a table, a queue) the file's own wins as a whole |
| `aws`, `http`, `mysql` | Both; the file's own stubs are asked first |
| `openapi` | Each file's contract checks its own `http` stubs |
| Every other key (`policy`, `limits`, ...) | The file's own, if it has the key |

- A path in an included file counts from that file. It may include others; a circle is an error.
- A stub that some tests do not use needs `"lenient": true` there, or those tests fail with "unused stub".
- For loops, functions and variables, write the file in [Jsonnet](jsonnet.md).
- With several files, the first one named wins: `"include": ["orders.json", "carrier.json"]`. A file that two of them
  include counts once.
- `--mockkit-record` does not write into a file with `include`: record a file of its own.

### `resources`

| Kind | You write | Notes |
|---|---|---|
| `tables` | `"orders": [{"pk": "o-1"}]` | A list of items. The key is `pk`. `[]` makes an empty table |
| | `"prices": {"key": "sku", "sort": "day", "items": [...]}` | Your own key names. `sort` (a sort key) and `items` can be left out. A key is text unless the first item gives it a number |
| | `"orders": {"gsi": {"by-status": {"key": "status", "sort": "day"}}, "lsi": {"by-day": {"sort": "day"}}, "ttl": "expires", "stream": true}` | Indexes with their keys (all attributes are in them), the TTL attribute, a stream |
| `queues` | `["ship", "jobs.fifo"]` | A name that ends in `.fifo` makes a FIFO queue |
| | `[{"name": "ship", "dead_letter": "ship-dead", "max_receive_count": 3}, "ship-dead"]` | Also `visibility_timeout`, `delay_seconds`, `content_based_deduplication` |
| `topics` | `["news"]` | |
| | `"prices": {"items": [], "region": "eu-west-1"}`, `{"name": "ship", "region": "eu-west-1"}` | A table, queue or topic in another Region, or with `account` in another account: [what a client gets](permissions.md#another-region-or-account) |
| `buckets` | `"labels": {"o-1.txt": "LBL-1", "o-1.json": {"$json": {"id": "o-1"}}}` | Key to text, or to JSON |
| | `"files": {"logo.png": {"$file": "logo.png"}}` | A file next to the mock file (`"file"` without the `$` works too) |
| | `"files": {"raw": {"$b64": "AAH/"}}` | Bytes as base64 |
| | `"out": {}` | An empty bucket |
| `subscriptions` | `[{"topic": "news", "to": "ship", "filter_policy": {"kind": ["order"]}}]` | `to` is a queue, or a function: `"lambda:mailer"`. Also `"filter_scope": "body"`, `"raw": true` |
| `rules` | `{"placed": {"pattern": {"source": ["shop"]}, "to": ["ship", "lambda:react"]}}` | Also `"bus": "shop"`, `"enabled": false` |
| `notifications` | `[{"bucket": "files", "to": "lambda:scan", "prefix": "in/"}]` | Also `suffix`, `events` (default `["ObjectCreated:*"]`). The first objects of the bucket send nothing |

These are made before your test starts, and they are gone when it ends. Making them is not counted as a call of
your test.

The last three decide who gets a message in a flow: see [routing](flows.md#routing-subscriptions-rules-and-notifications).
They are made where the things they connect are: a subscription in the Region and account of its topic, a rule (and its
bus) in those of its queues, a bucket in the Region its notifications go to.

Versioned buckets, an empty table with a number key, and anything else: make them in Python with the
[moto helpers](flows.md#moto) or boto3. For a service that the file's `resources` do not use, name it on the
marker, such as `@pytest.mark.mockkit(moto=["dynamodb"])`. `expect` can only check what `resources` declares;
check the rest in the test.

### `expect`

`expect` runs when the test body has passed, while the mocks are still on. A check that does not hold fails the
test, and the message shows both sides:

```text
expect.tables.orders: the table holds [{"pk": "o-1", "status": "paid"}]
  the file says [{"pk": "o-1", "status": "shipping"}]
```

| Check | You write | It holds when |
|---|---|---|
| `queues` | `"ship": [{"id": "o-1"}]` | The queue holds exactly these messages, in any order (in this order for a `.fifo` queue). A body that is a JSON object or list is compared as JSON; any other body as text (`"42"`) |
| `tables` | `"orders": [{"pk": "o-1", "status": "shipping"}]` | The table holds exactly these items, in any order. A DynamoDB set is written as a list, in any order |
| `buckets` | `"out": {"a.txt": "done"}` | The bucket holds exactly these keys with this content, written as in `resources` (text, `{"$json": ...}`, `{"$file": ...}` or `{"$b64": ...}`). `$json` compares as JSON, so spaces and key order do not matter, and [operators](reference.md#matching) work in it |
| `calls` | `{"sqs.SendMessage": 1, "s3.DeleteObject": 0}` | The call happened this many times; `0` means never. The name is the boto3 service name and the AWS name of the operation: `send_message` is `sqs.SendMessage`, `table.update_item` is `dynamodb.UpdateItem`. It is the name in a "no stub for ..." message and in a stub's `operation`. A wrong name is an error that lists the names that are close. This is also how to check a topic: `"sns.Publish": 1`. To check what was published, use `mockkit.verify("sns.Publish", match={...})` in the test |

The checks are exact: one message too many, or one field too many, fails. For a value that changes on every run,
use a match operator from the [reference](reference.md#matching), such as `{"$regex": "^o-"}` or
`{"$exists": true}`.

`queues`, `tables` and `buckets` look into moto, so each name must be in `resources`. `calls` works for stubbed
calls too. A call that has no stub already fails the test, so with stubs a count is most useful for "exactly
once"; a count of `0` is for services that moto answers. In the next file, `"plain": true` lets you write
DynamoDB values as plain JSON in a stub. Without it a stub uses DynamoDB's own form, `{"S": "o-2"}`. `resources`
and `expect` always take plain JSON:

<!-- file: examples/auto/mocks/test_orders/test_unpaid_order_is_skipped.json -->
```json
{
  "env": {"ORDERS_TABLE": "orders"},
  "aws": [
    {
      "service": "dynamodb",
      "operation": "GetItem",
      "plain": true,
      "match": {"TableName": "orders", "Key": {"pk": "o-2"}},
      "response": {"Item": {"pk": "o-2", "status": "new"}}
    }
  ],
  "expect": {"calls": {"dynamodb.GetItem": 1}}
}
```

> [!NOTE]
> - `expect.queues` sees every message the queue holds. A message that your code received and did not delete
>   is still in the queue, so it counts. So does a delayed message.
> - Looking at a queue does not take anything out of it.
> - If a check does not hold yet, mockkit waits up to `mockkit_settle` seconds (set in `pytest.ini`, default 1) for a call from
>   another thread, and looks again after each new call. A test whose checks hold does not wait.
> - `calls` with `0` is checked when the test body ends. A call that a thread makes later is not seen by it; use
>   `mockkit.verify(..., times=0, after=1)` in the test for that, where `mockkit` is the fixture the test takes
>   as an argument ([Mockito guide](mockito.md)).

## What can go wrong, and what mockkit does

| Mistake | What happens |
|---|---|
| The file name does not match a test | Error: no test uses this file, with the names that were expected |
| A misspelled section or key, such as `"expects"` or `"queue"` | Error when the file is loaded, with the allowed keys |
| `expect` names a queue that `resources` does not have | Error before the test starts |
| `{queue.shpi}` in `env` | Error before the test starts |
| The test body fails | The test fails with its own error; `expect` is not run on top of it |
| `--mockkit-fill` writes the file | `env`, `resources` and `expect` are kept as they are |
| `--mockkit-record` writes the file | `env` and `expect` are kept. A file with `resources` is refused: a recording holds real answers, not moto's |

## How much it saves

Lines of test code that only start or end a test, on four small sample apps:

| App | 0.6 | 0.7 | Lines in the mock file instead |
|---|---:|---:|---:|
| Refunds (DynamoDB, an HTTP payment, SQS) | 2 | 0 | 1 |
| Shipping (two HTTP calls) | 1 | 0 | 1 |
| Worker (SQS, S3, DynamoDB) | 2 | 0 | 1 |
| Orders with moto (`test_ship` on this page) | 9 | 0 | 10 |
| **Total** | **14** | **0** | **13** |

The number of lines you write stays about the same. What changes is where they are: the test file holds only
the call and its result, and the data sits in one JSON file per test, where `--mockkit-fill` also puts the stubs.
