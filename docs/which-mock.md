# Which mock, when

A mock is good when the test would notice a mistake in your code. This page helps you pick the simplest one that does,
and explains why mockkit fails a test that would not notice anything.

```mermaid
flowchart TB
    Q{"What does the code<br/>under test do?"}
    Q -->|"only computes"| N["<b>No mock</b><br/>plain asserts"]
    Q -->|"asks somebody else<br/>(API, model, Textract)"| S["<b>Stub</b><br/>one saved answer"]
    Q -->|"writes and reads<br/>its own data"| M["<b>moto or a simulator</b><br/>assert the state"]
    Q -->|"tells somebody<br/>(message, mail, payment)"| V["<b>Stub with a match</b><br/>assert what was sent"]
```

| The code | Use | The test notices |
|---|---|---|
| computes, formats, decides | nothing | a wrong result |
| asks an API, a model, Textract, a secret | a stub | a wrong reading of the answer, retries, errors |
| writes to a table, bucket or queue and reads it back | [`moto=[...]`](flows.md#moto) or [`simulators=[...]`](simulators.md) | wrong data, whatever calls the code used to write it |
| sends a message, a mail, a payment | a stub with a `match`, or `mockkit.verify(...)` | a wrong receiver, amount or text |

Google's testing book gives the same order: real code first, then a
[fake that behaves like the real thing, then stubs](https://abseil.io/resources/swe-book/html/ch13.html), and checks of
calls mostly for calls that change something outside.

**And your own Python functions?** Let them run. A test that replaces them proves little, and breaks with the first cleaning.
Two cases are left for [`mockkit.replace`](reference.md#a-python-function-in-the-way): something that mockkit cannot answer
(mail, a printer), and a crash in the middle of the work.

## One example of each

All of them run in CI: [examples/which](../examples/which).

**Nothing to mock.** Keep rules in functions that call nobody:

<!-- function: examples/which/test_which.py::test_the_text_of_a_refund -->
```python
def test_the_text_of_a_refund():
    assert paybacks.text(ORDER) == "19.90 for order o-1"
```

**What is sent.** One test says what the request must be. A stub in one line is enough ([more](reference.md#a-stub-in-one-line)):

<!-- function: examples/which/test_which.py::test_what_the_payment_service_is_asked -->
```python
def test_what_the_payment_service_is_asked(mockkit):
    mockkit.stub("POST /v1/refunds", {"json": {"order": "o-1", "cents": 1990}}, {"status": "paid"})
    assert paybacks.refund(ORDER) == "paid"
```

**What an answer means.** The other tests of the same call need no `match`: the test above looks at the request already.

<!-- function: examples/which/test_which.py::test_what_its_answer_means -->
```python
@pytest.mark.parametrize(
    ("status", "answer", "result"), [(200, {"status": "waiting"}, "waiting"), (422, {}, "declined")]
)
def test_what_its_answer_means(mockkit, status, answer, result):
    mockkit.stub("POST /v1/refunds", response=answer, status=status)
    assert paybacks.refund(ORDER) == result
```

**State.** Assert what the table holds, not which call wrote it. Then the code may change from `PutItem` to `UpdateItem`
and the test stays:

<!-- function: examples/which/test_which.py::test_the_order_says_that_it_was_refunded -->
```python
@pytest.mark.mockkit(moto=["dynamodb"])
def test_the_order_says_that_it_was_refunded(mockkit):
    mockkit.table("orders", ORDER)
    paybacks.note(ORDER, "paid")
    assert mockkit.items("orders") == [{**ORDER, "refund": "paid"}]
```

**A message.** Nobody reads it back in this test, so the stub compares it:

<!-- function: examples/which/test_which.py::test_the_warehouse_is_told -->
```python
def test_the_warehouse_is_told(mockkit):
    mockkit.stub("sqs.SendMessage", {"MessageBody": {"$json": ORDER}}, {"MessageId": "m-1"})
    assert paybacks.tell_warehouse(ORDER) == "m-1"
```

## Tests that would not notice

mockkit fails these two. Both passed before 0.11.

### A test that checks nothing

```python
def test_refund(mockkit):
    mockkit.stub("POST /v1/refunds", response={"status": "paid"})
    paybacks.refund(ORDER)
```

```text
weak test: this test checks nothing: stubs answered POST /v1/refunds, and no assert, verify or match looks at anything
```

It counts as a check when the test, one of its helpers or fixtures has an `assert`, `pytest.raises` or a call named like
one (`check_order(...)`), when a stub that was used has a `match`, or when the mocks answered an error: then "it does not
raise" is what the test shows.

### A request that no test looks at

Each test may leave a request alone. But when **no test of the whole run** looks at a call, a wrong key, queue or amount
passes everything. The run then ends with exit code 1:

```text
================ mockkit: requests no test looks at ================
A wrong request to these passes every test of this run:
sqs.SendMessage
  tests/test_refunds.py::test_told: inline#aws[0]
    "match": {"QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/returns", "MessageBody": "o-1"}
```

| You want | Write |
|---|---|
| to compare the request | the printed `match`, in one stub of one test. Read it first: it is what the code sent, mistake included |
| to look at it in the test | `mockkit.verify("sqs.SendMessage", match={...})`, or `mockkit.calls` |
| any request to be fine | `"match": {}` in the stub |

What counts as looking: a `match`, `verify`, `mockkit.calls`, `remember`, an [`answer` function](mockito.md), an
[OpenAPI contract](openapi.md), a [flow](flows.md) that hands the message to the next function, and a call that moto or a
simulator took in some test. Calls with nothing to look at are left out: errors, calls without input, HTTP calls whose
path says it all, and searches, logins and model calls sent with `POST`.

This is checked only when all tests were started and none failed: `pytest`, `pytest tests`, also with pytest-xdist. With `-k`, one file
or one test nothing is said, because the test that looks may be in the rest. A skipped test looks at nothing.

### A request sent twice

A stub without `times` answers any number of calls, so a customer may be paid twice and the test stays green. When the
same request goes out again, word for word, although the first one was answered well, the run ends with a note. The test
still passes:

```text
tests/test_refunds.py::test_paid: sent twice: POST /v1/refunds {"order": "o-1"} (#1, #2). If this is right, say so:
mockkit.verify("POST /v1/refunds", times=2)
```

| Looked at | Left out |
|---|---|
| HTTP `POST`; AWS calls that send, publish, create, run or submit | reads, and writes that change nothing the second time (`PutItem`, `PUT`) |
| calls that a stub answered | a second try after an error, a stub with `times`, an `answer` function, moto and simulators, [rough weather](weather.md) |
| requests without a key that makes them one | an idempotency key, a deduplication id, a client token |

Nothing is said when the test counts or reads the calls (`verify`, `mockkit.calls`).

## Settings

| Setting | Effect |
|---|---|
| `mockkit_weak = fail` | The default |
| `mockkit_weak = note` | The same text at the end of the run, and the run passes. Good for a first look at an old suite |
| `mockkit_weak = off` | Not checked |
| `@pytest.mark.mockkit(weak="off")` | One test, class or module may check nothing |

`strict=False` on the marker switches it off for that test, with the other checks at the end.

## Rules for coding agents

A [study of 1.2 million commits](https://arxiv.org/abs/2602.00409) found that coding agents add mocks to tests more often
than people do (36% of their commits against 26%), and advises to write the rules down. Copy this into `CLAUDE.md` or
`AGENTS.md`:

```markdown
## Tests with mockkit
- First choice: test a function that calls nobody, with plain asserts and no mock.
- Data the code writes and reads back: `@pytest.mark.mockkit(moto=["dynamodb"])`, then assert `mockkit.items("table")`.
- An answer from outside: `mockkit.stub("service.Operation", match, response)`, or a mock file next to the test.
- Every call has one test that states its request (`match`). The other tests of that call leave `match` out.
- Never copy a printed `match` without reading it: it is what the code sent, and may hold the bug.
- Do not use `mockkit_weak = off`, `strict=False`, `lenient` or `"match": {}` to get a test green. Ask first.
- Do not patch boto3 or requests with `unittest.mock`.
- To see that a test works, break the code once and watch it fail.
```
