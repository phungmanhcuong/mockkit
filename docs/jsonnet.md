# Mock files in Jsonnet

[Jsonnet](https://jsonnet.org) is JSON with variables, functions, loops and imports. mockkit evaluates a `.jsonnet` file
to JSON and goes on as with any mock file: the same keys, the same checks, the same messages.

```bash
uv add --dev "mockkit[jsonnet] @ git+https://github.com/phungmanhcuong/mockkit"
```

| Your mock files | Better |
|---|---|
| Short, and each is for one test | JSON: nothing to learn, and `--mockkit-fill` and `--mockkit-record` write it for you |
| Many rows or pages that differ in a number | Jsonnet: a loop |
| The same file ten times with one word changed | Jsonnet: a function, and `values=` in the test |
| A few tables or stubs that many tests need | JSON with [`include`](auto.md#include) is enough |

## An example

The code adds up all open invoices of a customer. DynamoDB gives them in pages, so the test needs more than one page:

<!-- file: examples/jsonnet/mocks/many.jsonnet -->
```jsonnet
// `count` invoices in pages of 50. Every fifth one is paid.
local lib = import 'invoices.libsonnet';

function(count=120) {
  aws: lib.pages([lib.invoice(n, if n % 5 == 0 then 'PAID' else 'OPEN') for n in std.range(1, count)], size=50),
}
```

What several files need is in a library. Name it `.libsonnet`: mockkit never takes such a file for a mock file.

<!-- file: examples/jsonnet/mocks/invoices.libsonnet -->
```jsonnet
// What the mock files of this folder share: small functions with good defaults.
{
  invoice(n, status='OPEN', cents=1000):: {
    customer: 'ann',
    id: 'i-%03d' % n,
    status: status,
    cents: cents,
  },

  // One answer to Query for each page. Every page but the last names its last item, and the next call starts there.
  pages(items, size):: [
    local last = std.length(items) - 1;
    local key(n) = { customer: items[n].customer, id: items[n].id };
    local to = std.min(from + size - 1, last);
    {
      service: 'dynamodb',
      operation: 'Query',
      plain: true,
      match: { ExclusiveStartKey: if from == 0 then { '$exists': false } else key(from - 1) },
      response: {
        Items: items[from:to + 1],
        [if to < last then 'LastEvaluatedKey']: key(to),
      },
    }
    for from in std.range(0, std.length(items) - 1)
    if from % size == 0
  ],
}
```

The tests use one file for two cases:

<!-- file: examples/jsonnet/test_overdue.py -->
```python
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import overdue  # noqa: E402


@pytest.fixture(autouse=True)
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.mark.mockkit("mocks/many.jsonnet")
def test_all_pages_are_counted():
    assert overdue.open_amount("ann") == {"invoices": 96, "cents": 96_000}


@pytest.mark.mockkit("mocks/many.jsonnet", values={"count": 50})
def test_a_page_that_is_exactly_full():
    assert overdue.open_amount("ann") == {"invoices": 40, "cents": 40_000}
```

## Values

A file that is a function takes `values`. Each argument should have a default, so that the file also works without them.

| Where | How |
|---|---|
| A test | `@pytest.mark.mockkit("mocks/order.jsonnet", values={"status": "unpaid"})` |
| A test whose file is [found by its name](auto.md) | `@pytest.mark.mockkit(values={"status": "unpaid"})` |
| In a test | `mockkit.load("mocks/order.jsonnet", values={"status": "unpaid"})` |
| An IAM policy | `policy={"file": "role.jsonnet", "values": {"table": "orders"}}` |

- Any JSON value will do: text, numbers, lists, objects.
- The values of a marker go to the files of that marker that are functions. A name such a file does not know is an error.
- One test for each variant:

```python
@pytest.mark.parametrize("status", [
    pytest.param(s, marks=pytest.mark.mockkit("mocks/order.jsonnet", values={"status": s})) for s in ("paid", "new")])
```

## Where it works

| File | Notes |
|---|---|
| Mock files | On the marker, in `Kit(...)`, `mockkit.load`, `story.given(stub=...)`. Found by the test's name: `<test>.jsonnet`; a `.json` and a `.jsonnet` file with one name are an error |
| `include`, `response_file` | JSON and Jsonnet files may name each other. Paths count from the file that names them |
| `*.cases.jsonnet` | [Tests without Python](cases.md), made by a loop. `mocks`, `input_file`, `event_file` and `output_file` may be Jsonnet too |
| IAM policies, OpenAPI documents | `"policy": "role.jsonnet"`, `"openapi": "api.jsonnet"` |

The content of a bucket is not evaluated: `{"file": "x.jsonnet"}` stores the text of that file.

## See what a file becomes

```bash
mockkit render mocks/order.jsonnet --value status=unpaid --value days=3
mockkit check mocks/order.jsonnet
```

A value is read as JSON if it can be (`3`, `true`, `[1]`), else as text. For the text `3` write `--value 'days="3"'`.

## What to know

- **mockkit does not write Jsonnet.** `--mockkit-fill` prints the new stub for you to copy. `--mockkit-record` is refused:
  record into a `.json` file and use that one: `local recorded = import 'recorded.json';`.
- **Jsonnet has no exact large numbers.** A whole number of 2<sup>53</sup> (9,007,199,254,740,992) or more is an error, because Jsonnet
  rounds it. Write long ids as text. In DynamoDB's own notation a number is text anyway: `{ N: '12345678901234567890' }`.
- **JSON inside a string**, such as the body of a message: `std.manifestJsonMinified({ id: 'o-1' })`.
- A key that starts with `$` needs quotes: `'$regex'`.
