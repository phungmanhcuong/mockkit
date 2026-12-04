# Coming from Mockito

Mockito lets a Java test check **what** a class called, **how often**, and **in what order**. mockkit 0.5 brings the
same checks to the AWS and HTTP calls of a Python test. Your stubs still say what the services answer. The checks
below say what your code must have sent.

| Mockito | mockkit | |
|---|---|---|
| `verify(mock).pay()` | `mockkit.verify("POST /v1/refunds")` | exactly once |
| `verify(mock, times(2))`, `never()`, `atLeast(1)`, `atMost(3)` | `times=2`, `times=0`, `at_least=1`, `at_most=3` | |
| `verify(mock, timeout(2000))` | `timeout=2` | waits for a call from another thread |
| `verify(mock, after(200))` | `after=0.2` | waits the whole time, so it can prove "never" or "at most" |
| `inOrder(a, b).verify(...)` | `mockkit.in_order("dynamodb.PutItem", "POST /v1/refunds")` | across AWS and HTTP |
| `ArgumentCaptor`, `assertArg` | the list that `verify` returns, `mockkit.calls` | each call has `.request` |
| argument matchers | `match=` (the stub match language) and `{"$unordered": [...]}` | |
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
payment service, marks the refund done, and sends an audit message from a background thread.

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
mockkit.verify(stub="pay")  # calls that the stub named "pay" answered
calls = mockkit.verify("POST /v1/refunds", match={"headers": {"Idempotency-Key": "${refund_id}"}})
assert calls[0].request["json"]["amount"] == 3000
```

- A target is `"service.Operation"` for AWS or `"METHOD /path"` for HTTP. A path can use placeholders:
  `"GET /v1/refunds/{id}"`.
- A typo fails at once (`dynamodb.PutItm: did you mean ['PutItem']?`), so `times=0` cannot pass by mistake.
- `match` uses the [stub match language](reference.md#matching). For AWS, add `plain=True` to write DynamoDB values
  as plain JSON.
- `verify` returns the matching calls, oldest first. Each has `.seq`, `.target`, `.stub` and `.request`.
- `mockkit.calls` lists every AWS and HTTP call of the test, numbered in the order they happened.

A failure lists every call:

```text
POST /v1/refunds: wanted exactly 1 call, got 2 (#3, #4)
  calls: #1 dynamodb.GetItem (refund.json#aws[0]), #2 dynamodb.PutItem (refund.json#aws[1]), ...
```

## in_order: in what order

```python
mockkit.in_order("dynamodb.PutItem", "POST /v1/refunds", "dynamodb.UpdateItem")
```

Calls you do not name are ignored. A target called more than once must be narrowed down to the call you mean,
because "PutItem, then POST" could otherwise pass by pairing with a later, second POST:

```python
first, second = mockkit.verify("POST /v1/refunds", times=2)
mockkit.in_order("dynamodb.PutItem", second)
```

## Calls from other threads

Code often sends a message from a background thread after the function has returned.

- **Wait for it:** `verify(..., timeout=2)` waits until the call is there.
- **Exactly once:** `verify(..., timeout=2, after=0.2)` waits for the call, then 0.2 s more, so a second call is
  counted too. `timeout` alone stops waiting at the first call.
- **Never:** `verify(..., times=0, after=0.5)`. `timeout` cannot prove "never", so mockkit refuses
  `times=0` with only `timeout`.
- **No stub in another thread:** that call raises an error inside the thread, where your test cannot see it. In
  0.4 the test passed with a warning; now it fails at the end and names the thread.
- **The end check waits:** while a stub is still unused at the end of the test, mockkit waits up to 1 second for
  a late call before it fails. A test whose stubs are all used does not wait. Change the time with the ini setting
  `mockkit_settle` or `Kit(settle=...)`.

> [!WARNING]
> A thread that is still running after the test ends calls the real service, because the mocks are gone by then.
> Wait for your threads in the test, or with `verify(..., timeout=...)`.

## Lists in any order

```json
"tags": {"SS": {"$unordered": ["refund", "customer-initiated"]}}
```

The request must hold the same items, in any order: no item missing, none extra. Items can be matchers, such as
`{"$regex": "^r-"}`; mockkit pairs every item with exactly one request item. With `"plain": true`, a list of strings
means a DynamoDB string set (`SS`) and a list of numbers a number set (`NS`): sets are the only DynamoDB values
without an order.

## lenient and name

```json
{"service": "dynamodb", "operation": "GetItem", "name": "order o-1", "lenient": true, "...": "..."}
```

- `"lenient": true`: the stub may stay unused, for example in a file shared by many tests. `times` still applies,
  and its calls still count for `verify`.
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

- The function gets a copy of the request: plain JSON with `plain=True`, typed DynamoDB values without it.
- What it returns is checked against the botocore shape, like a stub's response.
- `match`, `times`, `lenient` and `name` work as in a stub. Stubs and answers are tried in the order you add them.
- An error in the function names it: `answer dynamodb.GetItem raised KeyError: 'o-9'`.
- Keep it simple and free of state. To read back what the code wrote, use [moto](flows.md#moto).
- For HTTP, use a stub with `"template": true`.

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

## What mockkit leaves out

| Mockito / PowerMock | Why not |
|---|---|
| Fixed time and ids (`mockStatic(UUID.class)`) | `freezegun`, `time-machine` and `monkeypatch` do it; `$regex` and `${name}` check ids and times without it |
| `spy()` on a real HTTP service | it could send real payments from a test; moto answers AWS calls no stub matches |
| Skipping import-time code | boto3 clients made at import time are already answered |
| `when(...).thenReturn(...)` in Python | the JSON stubs do this; `answer` covers computed answers |
| `verifyNoMoreInteractions()` in every test | Mockito's own docs advise against it; strict stubs already fail unknown calls |
