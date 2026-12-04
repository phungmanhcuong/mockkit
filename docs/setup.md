# Setting up a test quickly

This page shows the fastest way to go from no tests to a passing test. Install mockkit first:

```bash
uv add --dev "mockkit @ git+https://github.com/phungmanhcuong/mockkit"
# or: pip install "mockkit @ git+https://github.com/phungmanhcuong/mockkit"
```

This page writes `uv run pytest`. Without uv, run `pytest` the way you usually do.

Then you need:
- one setting in `pytest.ini`, if your code uses AWS;
- one test;
- one run of `pytest --mockkit-fill` for each call your code makes.

A **stub** is a saved answer for one call your code makes, such as a DynamoDB read or a web API request. Stubs live
in a JSON file next to your test. mockkit writes these files for you; you only type the answers.

## 1. One setting instead of a conftest

Put this in `pytest.ini` in the folder you run `pytest` from (or under `[tool.pytest.ini_options]` in
`pyproject.toml`):

```ini
[pytest]
mockkit_offline = true
```

With this line, every test run gets:
- fake AWS keys;
- no AWS profile;
- the region `us-east-1` if none is set;
- a refusal for any call that would leave your machine for real AWS.

It also covers boto3 clients that your code makes at import time. Calls to a local address (LocalStack, a moto
server) still go through. `--mockkit-record` (recording real AWS answers) turns this setting off.

> [!NOTE]
> This setting is about AWS only. A project that calls only web APIs (no AWS) does not need it. A call to a web API
> still goes out if your code uses the API's real address, so point your code at mockkit's server with `{url}`
> (step 2).

## 2. Write the test

Name a mock file that does not exist yet. Put the environment variables your code reads in `env=`. They are set
when the test starts. So your code has to read them inside its functions. If your code reads a setting at the top of
a module, set that value in `conftest.py` or in your shell instead. Where your code
needs the base URL of an HTTP API, write `{url}`: mockkit replaces it with the address of its local HTTP server.

The file path is relative to the test file. `--mockkit-fill` creates the file and its folder.

Each test file starts with `import pytest` and an import of your own code (`import worker`, `import shipping`).

`test_worker.py`, for code that uses AWS:

<!-- function: examples/setup/test_worker.py::test_one_job -->
```python
@pytest.mark.mockkit(
    "mocks/one_job.json",
    env={
        "JOBS_QUEUE": "https://sqs.ap-southeast-1.amazonaws.com/123456789012/jobs",
        "IN_BUCKET": "in",
        "OUT_BUCKET": "out",
        "JOBS_TABLE": "jobs",
    },
)
def test_one_job():
    assert worker.run_once() == 1
```

`test_shipping.py`, for code that calls a web API:

<!-- function: examples/setup/test_shipping.py::test_book -->
```python
@pytest.mark.mockkit("mocks/booked.json", env={"CARRIER_URL": "{url}"})
def test_book():
    assert shipping.book("o-1", 500) == "in_transit"
```

## 3. Run it with `--mockkit-fill`

```bash
uv run pytest test_worker.py --mockkit-fill
```

The test fails, because nothing answers the first call yet. At the end of the run, mockkit says what it wrote:

```text
--------------------------------- mockkit fill ---------------------------------
added 1 stub to mocks/one_job.json (1 $todo left)
Fill in each $todo in these files, then run again.
```

`mocks/one_job.json` now holds one stub. Its `match` is the request your code really sent; its `response` is a
`$todo` that lists the fields the answer can have:

```json
{
  "aws": [
    {
      "service": "sqs",
      "operation": "ReceiveMessage",
      "match": {
        "QueueUrl": "https://sqs.ap-southeast-1.amazonaws.com/123456789012/jobs",
        "MaxNumberOfMessages": 1
      },
      "response": {
        "$todo": "fill in what the service answers; fields: Messages[{MessageId, ReceiptHandle, MD5OfBody, Body, ...}]"
      }
    }
  ]
}
```

A web API call gets a stub in an `http` list, where `json` is the body the API returns. One file can hold both
lists:

```json
{
  "http": [
    {"method": "POST", "path": "/v1/labels", "match": {"json": {"order": "o-1", "weight_g": 500}},
     "status": 200, "json": {"$todo": "fill in what the service answers"}}
  ]
}
```

## 4. Fill in the answer and run again

Replace the whole `{"$todo": ...}` object with the answer your test needs:

```json
"response": {
  "Messages": [{"MessageId": "m-1", "ReceiptHandle": "rh-1", "Body": "{\"id\": \"j-1\", \"key\": \"a.txt\"}"}]
}
```

For an HTTP call, replace the `{"$todo": ...}` under `"json"` with the body the API returns; `"status"` is already
there (200), so change it if the API answers otherwise.

Then run `uv run pytest test_worker.py --mockkit-fill` again. The code gets one call further each time, and mockkit
adds the next stub.

> [!NOTE]
> A call that returns nothing, such as SQS `DeleteMessage`, has no answer to fill in. Its stub gets a `$todo` line
> instead. Read the request, then delete the line, and the comma before it if it is the last line:
>
> ```json
> {"service": "sqs", "operation": "DeleteMessage", "match": {"ReceiptHandle": "rh-1"},
>  "$todo": "check the request above, then delete this line"}
> ```

## 5. Run it without the flag

When no `$todo` is left, plain `uv run pytest` passes. Commit the test and its mock file.

## What `--mockkit-fill` never does

| Never | Why it matters |
|---|---|
| Change a stub that is already in the file | Your answers and edits are safe on every run |
| Let a test pass while a `$todo` is left | Without the flag, a file that still holds a `$todo` does not load, so the test fails |
| Lose a stub when tests run in parallel | With pytest-xdist, workers that share a file take turns writing it |
| Miss a call that a background thread makes within 1 second | With the flag, it waits 1 second at the end of each test. For a slower thread, set `mockkit_settle = 5` (seconds) in `pytest.ini` |

## Help in a normal run

Without the flag, two messages help when a test fails:

- **A web API call that no stub answered:** a stub you can paste is shown under the failed test.
- **Web API stubs that were never used:** if nothing asked for mockkit's server address (`{url}` in `env=`, or
  `mockkit.url` in a test that takes the `mockkit` fixture as an argument), mockkit says your code may not be
  calling its server. Your code is probably still calling the real API.

Every stub mockkit offers is ready for the next run. Without the flag it is printed for you to paste; with the flag
it is written to the file:
- a time like `2026-12-04T10:55:29Z` becomes `{"$regex": ...}`, a pattern that matches any time, because the time
  is different on every run;
- a random id becomes a pattern for the same reason;
- JSON inside a text field, such as an SQS message body, becomes `{"$json": {...}}`, which compares the JSON
  inside the text instead of the exact text.

## How much it saves

We set up three small apps from an empty folder to a passing test, typing the same answers both times:

| App | Test runs, 0.5 → 0.6 | Lines written or pasted by hand, 0.5 → 0.6 |
|---|---|---|
| Refunds (DynamoDB, an HTTP payment, SQS from a thread) | 7 → 6 | 118 → 27 |
| Shipping (two HTTP calls) | 3 → 3 | 16 → 16 |
| Worker (SQS, S3, DynamoDB) | 6 → 6 | 87 → 27 |

For the shipping app the total stays at 16: fill wrote both stubs, but these stubs were short to write by hand
anyway, and the count includes the two lines of `pytest.ini`. The shipping app calls no AWS, so it does not need
that file; without it, the count is 14.

The number of runs stays almost the same. Each run stops at the first call that has no answer, because your code
needs a real answer before it can make the next call. What goes away is the copying:
- no conftest;
- no stubs pasted from the terminal;
- no copied timestamp that breaks the next run.

## What we left out, and why

| Idea | Why not |
|---|---|
| A separate test runner command | pytest options keep `-k`, `-x`, pytest-xdist, coverage and IDE runners working |
| A watch mode | [pytest-watcher](https://github.com/olzhasar/pytest-watcher) already re-runs tests on save |
| Made-up answers so one run finds every call | We tried it: the code failed on the made-up answer and stopped at the same call |
| `mockkit init` | With `mockkit_offline`, it would save two lines |
