# Coming from Mockito

Mockito lets a Java test check **what** a class called, **how often**, and **in what order**. mockkit 0.5 brings the
same checks to the AWS and HTTP calls of a Python test. Your stubs still say what the services answer. The checks
below say what your code must have sent.

| Mockito | mockkit | |
|---|---|---|
| `verify(mock).pay()` | `mockkit.verify("POST /v1/refunds")` | exactly once |
| `verify(mock, times(2))`, `never()`, `atLeast(1)`, `atMost(3)` | `times=2`, `times=0`, `at_least=1`, `at_most=3` | |
| `verify(mock, timeout(2000))` | `timeout=2` | waits for a call from another thread; **seconds**, not milliseconds |
| `verify(mock, after(200))` | `after=0.2` | waits the whole time, so it can prove "never" or "at most"; seconds |
| `inOrder(a, b).verify(...)` | `mockkit.in_order("dynamodb.PutItem", "POST /v1/refunds")` | across AWS and HTTP |
| `when(...).thenReturn(...)` | `mockkit.stub("dynamodb.GetItem", {...}, {...})` | [one line](reference.md#a-stub-in-one-line), or a mock file |
| the last stubbing wins | a `mockkit.stub` answers before the mock files | stubs of one test are asked in the order you wrote them |
| `ArgumentCaptor` | the list that `verify` returns, `mockkit.calls` | each call has `.request` |
| argument matchers | `match=` (the stub match language) and `{"$unordered": [...]}` | |
| `argThat(...)`, `assertArg(...)` | a function in `match` | [True, False or a failed assert](reference.md#a-function-as-a-check) |
| `mockStatic(Payment.class)`, `doThrow(...).when(spy)` | `mockkit.replace("payment.charge", raises=Declined)` | [a Python function gives way](reference.md#a-python-function-in-the-way), its arguments checked |
| `mockingDetails(mock).printInvocations()` | printed under a failed test | [what was sent](#when-a-test-fails) |
| `verifyNoMoreInteractions(mock)` | a note at the end of the run | only for a request [sent twice](which-mock.md#a-request-sent-twice) |
| `lenient()` | `"lenient": true` on a stub | unused is fine |
| `thenAnswer(...)` | `mockkit.answer("dynamodb.GetItem", fn)` | AWS only |
| strict stubs | on by default | an unused stub fails the test |

## Contents

- [The example](#the-example)
- [verify: how often](#verify-how-often)
- [in_order: in what order](#in_order-in-what-order)
- [Calls from other threads](#calls-from-other-threads)
- [Lists in any order](#lists-in-any-order)
- [lenient and name](#lenient-and-name)
- [answer: one function instead of many stubs](#answer-one-function-instead-of-many-stubs)
- [When a test fails](#when-a-test-fails)
- [What mockkit leaves out](#what-mockkit-leaves-out)

## The example

A refund service ([examples/mockito](../examples/mockito)) reads the order, saves a pending refund, calls the
payment service, marks the refund done, and sends an audit message from a background thread. Its
[conftest.py](../examples/mockito/conftest.py) sends the payment calls to `mockkit.url`, the local server that
answers the HTTP stubs:

```python
@pytest.fixture(autouse=True)
def env(monkeypatch, mockkit):
    monkeypatch.setenv("PAY_URL", mockkit.url)
```

- The code reads `PAY_URL` each time it calls (`f"{os.environ['PAY_URL']}/v1/refunds"`). Code that reads it once,
  at import time, would keep the real URL.
- Asking for `mockkit` in an `autouse` fixture turns the mocks on for every test in that folder. That is fine in
  `examples/mockito`, where every test uses mockkit. In a folder that mixes tests, leave out `autouse=True`, and
  ask for the fixture in each test that needs it: `def test_refund(mockkit, env):`.
- `"mocks/refund.json"` in the marker is a path from the test file's folder. The file has an `"aws"` list and an
  `"http"` list; the [reference](reference.md#top-level) lists every key.
- The audit thread makes one call and then ends. `refund` starts it, so the test cannot join it.
  `verify(..., timeout=2, after=0.2)` waits for that call and then watches 0.2 s more for a second one. It does not
  prove the thread has ended. When your test can reach the thread, join it: see
  [Calls from other threads](#calls-from-other-threads).

<!-- function: examples/mockito/test_refunds.py::test_a_refund_is_saved_then_paid_once -->
```python
@pytest.mark.mockkit("mocks/refund.json")
def test_a_refund_is_saved_then_paid_once(mockkit):
    assert refunds.refund("o-1", 3000)["status"] == "done"
    mockkit.verify("POST /v1/refunds")  # exactly once
    mockkit.in_order("dynamodb.PutItem", "POST /v1/refunds", "dynamodb.UpdateItem")
    mockkit.verify("sqs.SendMessage", timeout=2, after=0.2)  # sent by another thread, exactly once
```

We planted 10 bugs in the refund service and made 3 harmless changes, then ran two tests:

| Test | Bugs caught | False alarms |
|---|---:|---:|
| A careful 0.4 test: full stubs, `times: 1`, the call lists checked by hand | 10 of 10 | 3 of 3 |
| This test | 10 of 10 | 0 of 3 |

The careful 0.4 test failed on the harmless changes: a set written in another order, an audit thread that waited
0.3 s, and one extra read. This test does not.

## verify: how often

```python
mockkit.verify("POST /v1/refunds")  # exactly once, like Mockito's verify(mock)
mockkit.verify("POST /v1/refunds", times=0)  # never
mockkit.verify("dynamodb.GetItem", at_least=1)
mockkit.verify(stub="pay")  # the stub named "pay" answered exactly once
calls = mockkit.verify("POST /v1/refunds", match={"headers": {"Idempotency-Key": "${refund_id}"}})
assert calls[0].request["json"]["amount"] == 3000
```

- A target is `"service.Operation"` for AWS or `"METHOD /path"` for HTTP. A placeholder such as `{id}` in
  `"GET /v1/refunds/{id}"` stands for one path segment (no `/`). A target has no query string: check the query with
  `match={"query": {...}}`.
- `stub=` takes the same counts and options as a target, and can be combined with one. Give only one of `times`,
  `at_least` and `at_most`.
- `verify(stub="pay", times=0)` passes, but the end of the test then fails because the stub was never used. Mark
  such a stub `"lenient": true`.
- A misspelt AWS name fails at once (`dynamodb.PutItm: did you mean ['PutItem']?`), and so do a misspelt
  `${name}` and a misspelt `stub=` name. A misspelt HTTP path is not caught: `verify("POST /v1/refnds", times=0)`
  passes. Copy the path from your stub.
- `match` uses the [stub match language](reference.md#matching). Header names in `match` can have any case. For
  AWS, add `plain=True` to write the DynamoDB values in `match` as plain JSON.
- `${refund_id}` is a value an earlier stub remembered, here from a named group in the stub's `$regex`
  (`(?P<refund_id>...)`; see [stub memory](flows.md#remember-what-earlier-steps-saved)).
- `verify` returns the matching calls, oldest first. Each call has:
  - `.seq`: its number in the test, from 1.
  - `.kind`: `"aws"` or `"http"`; `.target`: `"dynamodb.PutItem"` or `"POST /v1/refunds"`.
  - `.stub`: the stub's `name`, or its place in the file (`refund.json#http[0]`); `"moto"` when moto answered;
    `None` when no stub answered.
  - `.request`, for AWS: the parameters, with typed DynamoDB values (`{"S": "o-1"}`). This stays typed even when you
    pass `plain=True` to `verify`; `plain=True` only changes how you write `match`.
  - `.request`, for HTTP: `method` and `path` (text), `query` (a dict of text; a repeated name gives a list),
    `headers` (a dict of text, names in lower case: `["headers"]["idempotency-key"]`), `body` (the body as text)
    and `json` (the parsed body, or `None` when it is not JSON).
- `mockkit.calls` lists every AWS and HTTP call of the test, numbered in the order they happened. A call that no
  stub answered is listed too, with `.stub` set to `None`.
- `verify(target)` counts every call to that target, also one that no stub answered. `verify(stub="pay")` counts
  only the calls that the stub named `pay` answered. So `verify(target)` can pass on a call that got a 501 or a
  `MockError`; to check that a stub really answered, use `stub=`.

A failure lists every call:

```text
POST /v1/refunds: wanted exactly 1 call, got 2 (#3, #4)
  calls: #1 dynamodb.GetItem (refund.json#aws[0]), #2 dynamodb.PutItem (refund.json#aws[1]), ...
```

## in_order: in what order

```python
mockkit.in_order("dynamodb.PutItem", "POST /v1/refunds", "dynamodb.UpdateItem")
```

`in_order` checks the calls made so far. It does not wait, so for a call from another thread, run
`verify(..., timeout=...)` first. Each step is a target or a call that `verify` returned; a stub name is not a step.

Calls you do not name are ignored. A target called more than once must be narrowed down to the call you mean,
because "PutItem, then POST" could otherwise pass by pairing with a later, second POST:

```python
first, second = mockkit.verify("POST /v1/refunds", times=2)
mockkit.in_order("dynamodb.PutItem", second)
```

## Calls from other threads

Code often sends a message from a background thread after the function has returned.

- **Wait for it:** `verify(..., timeout=2)` waits until the call is there. With no count, it still means exactly
  once: if two calls are already there, it fails. To only wait for at least one, write `at_least=1, timeout=2`.
- **Exactly once:** `verify(..., timeout=2, after=0.2)` waits for the call, then 0.2 s more, so a second call is
  counted too. `timeout` alone stops waiting as soon as the count is reached: with `times=2`, a third call that
  comes later is missed unless you add `after`.
- **Never, or at most N:** `verify(..., times=0, after=0.5)` or `verify(..., at_most=1, after=0.5)`. `timeout`
  cannot prove these, because it stops waiting as soon as the count is reached, and 0 calls is reached at once. So
  mockkit refuses `timeout` with `times=0` or `at_most`.
- **No AWS stub in another thread:** that call raises an error inside the thread, where your test cannot see it.
  In 0.4 the test passed with a warning; now it fails at the end and names the thread, even with `strict=False`.
  This also happens when the error does reach your test, for example through `future.result()` inside
  `pytest.raises(MockError)`: mockkit cannot tell. Give such calls a stub.
- **No AWS stub in the test's own thread:** your code gets a `MockError` (`from mockkit import MockError`). It is
  a kind of `AssertionError`, not a botocore error, so `except ClientError` does not catch it, but `except
  Exception` does. If your code catches it, the test can pass, so use `verify(..., times=0)` for calls that must
  not happen.
- **No HTTP stub, in any thread:** the code gets a 501 answer, and the test fails at the end.
- `strict=False` on the marker (`@pytest.mark.mockkit("shared.json", strict=False)`) turns off the end checks:
  unused stubs, and HTTP calls no stub answered in any thread. Only AWS calls with no stub in other threads still
  fail the test.
- The end-of-test wait (`mockkit_settle`) is a safety net, not a check. To test that a thread made a call, use
  `verify(..., timeout=...)`.
- **The end check waits:** while a stub that is not `lenient` is still unused at the end of the test, mockkit waits
  up to 1 second for a late call before it fails. A test whose stubs are all used does not wait. Change the time
  in seconds in your pytest settings (`0` turns the wait off). In `pyproject.toml` that is:

  ```toml
  [tool.pytest.ini_options]
  mockkit_settle = 0.5
  ```

> [!WARNING]
> A thread that is still running after the test ends calls the real service, because the mocks are gone by then.
> Join or shut down your threads before the test ends. `verify(..., timeout=...)` is not enough: it returns when
> the call has arrived, not when the thread has finished.

## Lists in any order

```json
"tags": {"SS": {"$unordered": ["refund", "customer-initiated"]}}
```

The request must hold the same items, in any order: no item missing, none extra. Items can be matchers, such as
`{"$regex": "^r-"}`; mockkit pairs every item with exactly one request item. `$unordered` works anywhere in a
`match`: AWS parameters, DynamoDB lists and HTTP JSON bodies.

- A typed DynamoDB list holds typed items: `{"L": {"$unordered": [{"S": "refund"}, {"S": "customer-initiated"}]}}`.
- An HTTP JSON body goes under `json`: `"match": {"json": {"tags": {"$unordered": ["refund", "vip"]}}}`.

With `"plain": true` on the stub, write the items as plain values. This matches a list (`L`, what boto3 stores for
a Python list) or a set (`SS` or `NS`, what it stores for a Python set), in any order:

```json
{"service": "dynamodb", "operation": "PutItem", "plain": true, "response": {},
 "match": {"Item": {"tags": {"$unordered": ["refund", "customer-initiated"]}}}}
```

To insist on one type, leave out `plain` and write it typed, as in the first example.

## lenient and name

```json
{"service": "dynamodb", "operation": "GetItem", "name": "order o-1", "lenient": true, "...": "..."}
```

- `"lenient": true`: the stub may stay unused, for example in a file shared by many tests. `times` still applies,
  and its calls still count for `verify`.
- `"times": 2` on a stub is a limit: the stub answers at most 2 calls. It does not check that 2 calls happened,
  unlike Mockito's `times(2)`. For an exact count, use `verify(..., times=2)`.
- A stub without `times` answers any number of calls. So a bug that sends the same call twice passes, unless a
  `verify` checks the count.
- `"name"`: shown in messages and in `mockkit.calls`, and usable as `verify(stub="order o-1")`. Names must be unique
  in a test, across AWS and HTTP stubs.

## answer: one function instead of many stubs

<!-- function: examples/mockito/test_refunds.py::test_one_function_answers_every_order -->
```python
def test_one_function_answers_every_order(mockkit):
    totals = {"o-1": 1000, "o-2": 2000, "o-3": 3000, "o-4": 4000}
    mockkit.answer("dynamodb.GetItem", lambda r: {"Item": {"total_cents": totals[r["Key"]["pk"][6:]]}}, plain=True)
    assert refunds.order_summary(list(totals)) == totals
```

Four stubs (12 lines of JSON) become one function.

- `plain=True` applies to everything: the function gets the request as plain JSON, returns plain JSON, and
  `match=` is written in plain JSON too. Without it, all three use typed DynamoDB values.
- What it returns is checked against the botocore shape, like a stub's response.
- `match`, `times`, `lenient` and `name` work as in a stub. Like a stub, an answer that is never used fails the
  test, unless `lenient=True`. A call it answers counts for `verify`, also when the function raises an AWS error.
- The first one that matches answers: each `mockkit.stub` of the test, then the stubs of the `@pytest.mark.mockkit`
  files, then the answers. So an `answer` is the fallback, and one `mockkit.stub` makes an exception. Among several
  answers, add the narrow ones (with `match=`) before a general one.
- To answer with an AWS error, raise a `ClientError` or any other botocore error (`BotoCoreError`, such as
  `ReadTimeoutError`). It reaches your code as it would from AWS:

  ```python
  from botocore.exceptions import ClientError


  def missing(request):
      raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "GetItem")
  ```

  Any other error from the function counts as a bug in the test and fails it, naming the function.
- The test above has no `@pytest.mark.mockkit` marker: asking for the `mockkit` fixture is enough to turn the
  mocks on.
- An error in the function names it: `answer dynamodb.GetItem raised KeyError: 'o-9'`.
- Keep it simple and free of state. To read back what the code wrote, use [moto](flows.md#moto).
- For HTTP, use a stub with [`"template": true`](reference.md#http-stubs-http-).

## When a test fails

When your code turns a missing HTTP stub into another error (`KeyError: 'id'`, `HTTPError: 501`), mockkit adds a
note under the error that names the real cause:

```text
----------------------------------- mockkit ------------------------------------
POST /v1/refunds (#3): no stub answered
  refund.json#http[0]: match.headers.idempotency-key: stub wants 'r-6f1c0e2b9a7d', request has '3f9e...'
```

The note also names a stub that was used up (`times`), a remembered value that no call has set yet, and AWS calls
with no stub in other threads. It is printed even with `--show-capture=no`.

Below it stands what the code sent, for every failed test that called something:

```text
---------------------------- mockkit: what was sent ----------------------------
#1 dynamodb.GetItem {"TableName": "orders", "Key": {"pk": "ORDER#o-1"}}
   answered by refund.json#aws[0]
#2 POST /v1/refunds {"order": "o-1", "cents": 1990}
   answered by test_refunds.py:12: stub POST /v1/refunds
```

DynamoDB values are plain, values under names such as `password` or `token` are hidden, and of more than 20 calls you
see the first five and the last fifteen.

## What mockkit leaves out

| Mockito / PowerMock | Why not |
|---|---|
| Fixed ids (`mockStatic(UUID.class)`) | `mockkit.replace("uuid.uuid4", returns=...)` or `monkeypatch` does it; `$regex` and `${name}` check ids without it. For the time there is [`mockkit.clock`](flows.md#time) |
| `spy()` on a real HTTP service | it could send real payments from a test. For AWS, [moto](flows.md#moto) can answer the calls no stub matches, if you turn it on; otherwise such a call fails |
| Skipping import-time code | boto3 clients made at import time are already answered |
| `verifyNoMoreInteractions()` in every test | Mockito's own docs advise against it. Use `verify` with a count for the calls that matter: a second call to a stub without `times` passes, and so does a "no stub" error that your code catches in the test's own thread. The same `POST` or message sent twice is [noted](which-mock.md#a-request-sent-twice) |
