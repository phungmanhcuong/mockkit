# Writing stories

A story is a normal pytest test written as **Given / When / Then** in business words. Developers read the code;
product owners and QA read the [living document](stories.md) that the same tests write. Stub files stay behind the
words, named after the business fact they make true.

```python
from mockkit.story import feature

pytestmark = feature("Stock")


def test_customer_cannot_reserve_more_than_in_stock(story):
    """A customer cannot reserve more kettles than are in stock."""
    story.given("12 kettles are in stock", stub="stock/kettles_12_cannot_cover_50")
    reservation = story.when("the customer reserves 50 kettles", inventory.reserve, "kettle", 50)
    with story.then("the reservation is refused as out of stock"):
        assert reservation.raised(inventory.OutOfStock)
```

- No step-definition files, no regular expressions, no Gherkin: the steps are the test.
- Checks are plain `assert`s, so pytest's assertion messages and diffs work as usual.
- Everything else in mockkit works unchanged: retries, OpenAPI checks, strict teardown checks, recordings.

## Contents

- [The `story` fixture](#the-story-fixture)
- [Given: stubs named by business fact](#given-stubs-named-by-business-fact)
- [When: the action under test](#when-the-action-under-test)
- [Then: plain asserts](#then-plain-asserts)
- [Features, titles and examples](#features-titles-and-examples)
- [Rules, backgrounds and tables](#rules-backgrounds-and-tables)
- [Planned stories](#planned-stories)
- [When a story fails](#when-a-story-fails)
- [The living document](#the-living-document)
- [Stories with a service simulator](#stories-with-a-service-simulator)
- [Style rules](#style-rules)

## The `story` fixture

Set up mockkit as in [Getting started](getting-started.md) (fake AWS credentials and region in a `conftest.py`; the
plugin answers boto3 calls itself, no `endpoint_url` needed). Then ask for `story` in the test. It comes with mockkit's plugin and uses the same `mockkit` fixture underneath, so the
test still fails when a stub is never used or a request breaks an OpenAPI contract.

## Given: stubs named by business fact

```python
story.given("12 kettles are in stock", stub="stock/kettles_12")  # mocks/stock/kettles_12.json
story.given("the carrier creates labels", stub="shipping/label_created")
story.given("two warehouses", stub=["stock/kettles_12", "stock/mugs_3"])  # several files
story.given("a teapot", stub={"aws": [...]})  # a mock document built in Python
```

- `stub="stock/kettles_12"` loads `mocks/stock/kettles_12.json`, relative to the folder of the test file. Change
  `mocks` with the ini setting `mockkit_mocks_dir` (empty: stubs sit next to the test).
- A name that ends in `.json` is a path relative to the test file's folder and does not use `mockkit_mocks_dir`; use
  it to share stubs between folders (`stub="../shared/kettles_12.json"`).
- A missing file fails the step: `no stub file for 'stock/kettles_12': looked for mocks/stock/kettles_12.json`.
- `stub` is optional: a Given can state context that needs no data.

Stub files use mockkit's normal format; the [reference](reference.md) lists every key (`times` for one-shot
stubs, AWS errors, `plain` DynamoDB values, how relative `openapi` paths resolve). An AWS stub names the service and operation;
an HTTP stub names the method and path. Both can `match` on the request:

```json
{
  "description": "The carrier creates a label; requests and responses follow its OpenAPI contract.",
  "openapi": "../../../howto/specs/carrier_labels.yaml",
  "http": [
    {"method": "POST", "path": "/v1/labels", "status": 201,
     "json": {"order_id": "o-9", "weight_g": 750, "label_url": "https://labels.example/o-9.pdf"}}
  ]
}
```

Point the code under test at `mockkit.url` (the `story` fixture uses the same `mockkit` fixture, so ask for both
when you need it, or set the URL in an autouse fixture as in [examples/stories/conftest.py](../examples/stories/conftest.py)).

### One source for the words and the data: `Fact`

When the numbers in the sentence are the numbers in the stub, build both in one place so they cannot drift apart:

```python
from mockkit.story import Fact


def in_stock(sku: str, qty: int) -> Fact:
    return Fact(
        f"{qty} {sku}s are in stock",
        {
            "aws": [
                {
                    "service": "dynamodb",
                    "operation": "GetItem",
                    "plain": True,
                    "match": {"Key": {"pk": f"SKU#{sku}"}},
                    "response": {"Item": {"pk": f"SKU#{sku}", "qty": qty}},
                }
            ]
        },
    )


story.given(in_stock("kettle", 12))
```

`run=` sets things up with code, e.g. a moto table: `story.given("12 kettles", run=lambda: mockkit.table(...))`.

Passing a `Fact` and `stub=` together is a `TypeError`: put the stub inside the `Fact`.

## When: the action under test

Pass the function and its arguments. The action runs at once and you get a `Result`:

```python
reservation = story.when("the customer reserves 50 kettles", inventory.reserve, "kettle", 50)
```

For an action that takes several lines, or for `async` code, use the `with` form and set `result.value` yourself:

```python
with story.when("the clerk reserves 2 kettles and 1 mug") as result:
    inventory.reserve("kettle", 2)
    result.value = inventory.reserve("mug", 1)

with story.when("the clerk reserves 2 kettles") as result:  # in an async test
    result.value = await inventory.reserve_async("kettle", 2)
```

Passing an `async def` function to `story.when(text, action)` is a `TypeError`: it would only create a coroutine.

What `when` does with errors:

| The action… | `when` |
|---|---|
| returns | `result.value` is the return value |
| raises a business error (any `Exception`) | keeps it in the `Result` for a Then to check |
| makes an AWS call no stub matches (`MockError`) | fails the When step at once: a test problem, never a business outcome |
| makes an HTTP call no stub matches | the code gets a `501` answer; the test fails at the end and names this step |
| fails an `assert` written inside a `with story.when` block | fails the When step: put checks in a Then |

(An `AssertionError` raised by the function passed to `story.when(text, action)` is code under test raising, so it
is kept like any other error; an `assert` you write in a `with story.when` block is a check in the wrong place.)

An error that no Then looks at fails the test with that error, at the next `when` or at the end of the story. A
Then that fails while such an error is waiting shows it as the cause. If a Then reads `result.value` and the action
had raised, the failure is reported on the When.

For steps that hand messages to each other, see [Testing a whole flow](flows.md).

## Then: plain asserts

```python
with story.then("the reservation is refused as out of stock"):
    assert reservation.raised(inventory.OutOfStock)

with story.then("the message names what was missing"):
    assert reservation.raised(inventory.OutOfStock, match=r"50 requested, 12 available")

with story.then("the customer is quoted 15.00"):
    assert quote.value == 1500
```

- `result.value`: the return value; if the action raised, reading it raises that error, so the failure shows it.
- `result.raised(Kind, match=None)`: `True` when the action raised that kind of error and, with `match`, its message
  matches the regular expression (`re.search`, as in `pytest.raises`). It counts as checked only when it matches, so
  `assert not result.raised(KeyError)` cannot hide an unexpected error.
- `result.error`: the exception, or `None`. Reading it counts as checked, so prefer `raised(Kind, match=...)`.
- A story can have several Thens; an error may be checked in any of them.

### A step that does nothing fails

A sentence with nothing behind it must not count as passed, so these fail the test:

| Written | Message |
|---|---|
| `story.then("10 kettles are left")` | `did nothing: write "with story.then(...):" and check the outcome in the block` |
| `with story.then("10 kettles are left"): pass` | `checks nothing: its block is empty` |
| `story.when("the customer reserves 2 kettles")` | `did nothing: pass the action, ...` |

A test of sentences only is something else: a [planned story](#planned-stories).

### Checking the calls your code makes

The request is checked by the stub: `match` in a Given's stub states what the code must send (keys, body fields,
`json_exact` for a whole body), and a call that does not match fails the step that made it. Say it in the Given's
words: "the payment service accepts a charge of SGD 31.50 for order o-9".

## Features, titles and examples

- `feature("Stock")` groups scenarios in the document. Use it as `pytestmark = feature("Stock")` for a whole module
  (a list, `pytestmark = [feature("Stock"), pytest.mark.slow]`, when the module has other marks) or as a decorator on
  one test. Stories without a feature are listed under "General"; tests that do not use `story` are left out.
- It is a registered pytest marker: `pytest -m feature` runs every story with a feature. `-k` and `-m` do not see
  the feature's name; to run one feature, select its files (`pytest tests/stories/test_stock.py`).
- The scenario title is the first line of the test's docstring; without one, the test name in words.
- The first paragraph of the module docstring is printed under its feature.
- `@pytest.mark.parametrize` cases become one scenario with an examples table, steps shown for the first case (or
  the failing one). Give each case an `id` in business words:

```python
@pytest.mark.parametrize(
    "qty", [pytest.param(0, id="sold out"), pytest.param(1, id="last one"), pytest.param(250, id="pallet")]
)
def test_stock_is_reported_as_stored(story, qty):
    """Stock is reported exactly as the warehouse stores it."""
    story.given(in_stock("kettle", qty))
    stock = story.when("the clerk looks up kettles", inventory.get_stock, "kettle")
    with story.then(f"the clerk sees {qty} kettles"):
        assert stock.value == qty
```

## Rules, backgrounds and tables

```python
SHELF = [{"product": "kettle", "qty": 12}, {"product": "mug", "qty": 3}]


@pytest.fixture(autouse=True)
def shop(story, mockkit):
    story.given("these products are in stock", table=SHELF, run=lambda: fill(mockkit, SHELF))


@feature(rule="Nobody gets more than there is")
class TestLimits:
    def test_the_last_ones(self, story): ...
```

| | In the document |
|---|---|
| **Rule**: `feature(rule="...")` on a class or a test, `feature("Stock", rule="...")` for a module | The stories stand under "Rule: ...", as examples of it. The feature's name comes from the module |
| **Background**: a Given that a fixture tells | Said once at the top, when all stories of the feature begin with it. One that a test tells stays with its story |
| **Table**: `table=` on `given`, `then` and `Fact`, a list of dicts | Shown under the step, also when a test fails. Use the same list in `run`, `stub` or the check, so that words and data agree |
| **And** | The same word again is written as "And". You always write `given`, `when`, `then` |

Working example: [test_opening_day.py](../examples/stories/test_opening_day.py), and [what it looks like](stories.md#opening-day).

## Planned stories

Write the sentences first, with product owners, and the code later. A test that holds nothing else is **planned**:

```python
def test_a_customer_gives_kettles_back(story):
    """A customer can give kettles back."""
    story.given("a customer has 2 kettles")
    story.when("the customer gives 1 back")
    story.then("13 kettles are in stock")
```

pytest skips it (`planned: only words so far`, see `pytest -rs`), and the document shows it with 🚧 instead of ✅. As soon as
one step has code, every step needs some.

## When a story fails

pytest prints its usual output and adds a **Story** section that names the business step. This is real output with
a bug planted in `invoice_total` (it reads the subtotal instead of the total):

```text
E           AssertionError: assert '$28,940.00' == '$31,544.60'
E             - $31,544.60
E             + $28,940.00
E           [mockkit story] Then failed: the total is $31,544.60
------------------------------------ Story -------------------------------------
✅ Given the Meridian Cloud invoice is scanned
✅ When the invoice total is extracted
❌ Then the total is $31,544.60  — assert '$28,940.00' == '$31,544.60'
   (the test stopped here)
```

Icons: ✅ passed, ❌ an expectation failed or a problem was found after the test (an HTTP call no stub answered, a
broken contract, a stub never used), 💥 the step itself broke (an exception, or an AWS call no stub matches).
A stub mismatch shows the line that differed:

```text
💥 When the customer reserves 50 kettles  — MockError: no stub for dynamodb.UpdateItem; kettles_12_cannot_cover_50.json#aws[0]: match.ConditionExpression: stub wants 'qty >= :n', request has 'qty > :n'
```

Problems found after the test body (a request that broke the OpenAPI contract, an HTTP call no stub answered, a stub
never used) are tied to the step during which they happened:

```text
❌ When a label is requested for 750 g  — request POST /labels breaks the contract: body at weight_g: '750' is not of type 'integer'
```

On Python 3.11 and later the step is also added to the exception as a note, so it shows in any traceback.

## The living document

```bash
pytest examples/stories examples/flows --mockkit-stories=docs/stories.md
```

writes [docs/stories.md](stories.md): a summary table per feature, then every scenario with its steps, ✅ / ❌ / ⏭️ / 🚧,
the examples table, skip and expected-failure reasons, and a collapsed block with links to the test and its stubs.

- Deterministic: sorted, no timestamps, paths from the project or from `~`, so it can be committed and reviewed in a
  pull request.
- Works with `pytest -n auto` (pytest-xdist): the output equals a serial run.
- A run with `-k` or `-m` that leaves tests out, or that stops early (`-x`, `--maxfail`), says so at the top
  ("Partial run").
- `--collect-only`, `--setup-plan`, an interrupted run and a run that collected nothing never overwrite it.
- The document states that services were answered from stubs; it does not replace tests against real services.

mockkit's own test suite fails when the committed `docs/stories.md` differs from what the examples produce, so the
document cannot go stale. The same check fits any project:

```bash
pytest tests --mockkit-stories=docs/stories.md && git diff --exit-code docs/stories.md
```

## Stories with a service simulator

A story can tell a test that a service simulator (or moto, or LocalStack) answers instead of mockkit's stubs. Turn
AWS stubs off, so mockkit leaves the AWS calls alone; the steps, the failure report and the living document work as
usual:

```ini
# pytest.ini (or [tool.pytest.ini_options] in pyproject.toml): for every test
mockkit_aws = false
```

or for one test, `@pytest.mark.mockkit(aws=False)`. When the simulator holds one service and stubs answer the others, leave
[only that one](simulators.md#leave-one-service-to-another-tool). The Given is then a sentence, with the setup as plain code under
it; a When block keeps an error for the Then to check:

```python
def test_a_failed_job_comes_back(story, sqs_client, sqs_simulator):
    """A job that is not deleted comes back after its visibility timeout."""
    story.given("a queue with one job")
    url = sqs_client.create_queue(QueueName="jobs")["QueueUrl"]
    sqs_client.send_message(QueueUrl=url, MessageBody="job")

    with story.when("a worker takes it, crashes, and 31 seconds pass"):
        sqs_client.receive_message(QueueUrl=url)
        sqs_simulator.clock.advance(31)

    with story.then("the job is visible again"):
        assert sqs_simulator.inspect("jobs").visible_bodies == ["job"]
```

With AWS stubs off, an AWS stub in a Given (`stub=` with an `aws` section) is refused with a reason, and `moto=` or
record mode cannot be used. HTTP stubs still work.

## Style rules

1. **One behaviour per story**, named in its docstring as a rule: "A customer cannot reserve more kettles than are
   in stock."
2. **Business words in the steps**: amounts, products, people. No table names, status codes or function names.
3. **Name stub files after the fact they make true**: `stock/kettles_12.json`, `pricing/singapore_gst_9_percent.json`.
   When the sentence and the data share numbers, use a `Fact`. A stub for a conditional write also states what it
   refuses, so its name says that too: `stock/kettles_12_cannot_cover_50.json`.
4. **State every precondition the Then depends on.** If the Then says "12 kettles", a Given says so.
5. **Units and currency in the words**: "SGD 10.00", "750 g".
6. **Examples get business ids**: `id="sold out"`, not `id="0"`.

Working examples: [examples/stories](../examples/stories) (stock, catalogue, pricing, shipping, invoicing).
