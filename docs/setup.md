# Setting up a test quickly

This page shows the fastest way to go from no tests to a passing test. You need three things:
- one line in `pytest.ini`;
- one test;
- one run of `pytest --mockkit-fill` per call your code makes.

mockkit writes the stub files. You only type the answers.

## 1. One line instead of a conftest

```ini
[pytest]
mockkit_offline = true
```

With this line, every test run gets:
- fake AWS keys;
- no AWS profile;
- a refusal for any call that would leave your machine for real AWS.

It also covers boto3 clients that your code makes at import time. Calls to a local address (LocalStack, a moto
server) still go through. `--mockkit-record` turns this setting off, because recording needs real AWS.

## 2. Write the test

Name a mock file that does not exist yet. Put the environment variables your code reads in `env=`. Where your code
needs the base URL of an HTTP API, write `{url}`: mockkit replaces it with the address of its local HTTP server.

<!-- function: examples/setup/test_worker.py::test_one_job -->
```python
@pytest.mark.mockkit(
    "mocks/one_job.json",
    env={"JOBS_QUEUE": QUEUE, "IN_BUCKET": "in", "OUT_BUCKET": "out", "JOBS_TABLE": "jobs"},
)
def test_one_job():
    assert worker.run_once() == 1
```

<!-- function: examples/setup/test_shipping.py::test_book -->
```python
@pytest.mark.mockkit("mocks/booked.json", env={"CARRIER_URL": "{url}"})
def test_book():
    assert shipping.book("o-1", 500) == "in_transit"
```

## 3. Run it with `--mockkit-fill`

```bash
pytest test_worker.py --mockkit-fill
```

The test fails, because nothing answers the first call yet. At the end of the run, mockkit says what it wrote:

```text
--------------------------------- mockkit fill ---------------------------------
added 1 stub to mocks/one_job.json (1 $todo left)
Fill in each $todo in these files, then run again.
```

The new stub holds the request your code really sent. The answer is a `$todo` that lists the fields the answer can
have:

```json
"response": {
  "$todo": "fill in what the service answers; fields: Messages[{MessageId, ReceiptHandle, MD5OfBody, Body, ...}]"
}
```

## 4. Fill in the answer and run again

Replace the `$todo` with the answer your test needs, then run `pytest --mockkit-fill` again. The code gets one call
further each time, and mockkit adds the next stub.

> [!NOTE]
> A call that returns nothing, such as SQS `DeleteMessage`, has no answer to fill in. Its stub gets the line
> `"$todo": "check the request above, then delete this line"` instead. Read the request, then delete the line.

## 5. Run it without the flag

When no `$todo` is left, plain `pytest` passes. Commit the test and its mock file.

## What `--mockkit-fill` never does

| Never | Why it matters |
|---|---|
| Change a stub that is already in the file | Your answers and edits are safe on every run |
| Let a test pass while a `$todo` is left | A stub that still holds `$todo` refuses to load in a normal run |
| Lose a stub when tests run in parallel | With pytest-xdist, workers that share a file take turns writing it |
| Miss a call made by a background thread | It waits `mockkit_settle` seconds (default 1) at the end of each test |

## Help in a normal run

Without the flag, two messages help when a test fails:

- **An HTTP call nothing answered:** the stub to paste is shown under the failed test. Before 0.6 it was shown
  only when the test otherwise passed.
- **HTTP stubs that were never used:** when nothing read `mockkit.url`, mockkit says that your code never called
  its server. Your code is probably still calling the real API.

Suggested stubs are also easier to use:
- a timestamp becomes a pattern, so the next run still matches;
- JSON text, such as an SQS message body, becomes `{"$json": ...}`;
- random ids become a pattern, as before.

## How much it saves

We set up three small apps from an empty folder to a passing test, typing the same answers both times:

| App | Test runs, 0.5 → 0.6 | Lines written or pasted by hand, 0.5 → 0.6 |
|---|---|---|
| Refunds (DynamoDB, an HTTP payment, SQS from a thread) | 7 → 6 | 118 → 27 |
| Shipping (two HTTP calls) | 3 → 3 | 16 → 16 |
| Worker (SQS, S3, DynamoDB) | 6 → 6 | 87 → 27 |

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
