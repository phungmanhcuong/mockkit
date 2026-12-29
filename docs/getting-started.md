# Getting started

## 1. Install

```bash
uv add --dev "mockkit @ git+https://github.com/phungmanhcuong/mockkit"
```

Add the `textract` extra (`mockkit[textract]`) only if you build Textract responses from documents. The pytest plugin
registers itself; there is nothing to configure.

## 2. Lay out the tests

```text
tests/
├── pytest.ini             # one line: mockkit_offline = true
├── mocks/                 # one JSON file per scenario, named after the behaviour
│   ├── order_found.json
│   └── payment_declined.json
└── test_orders.py
```

`pytest.ini` (or `[tool.pytest.ini_options]` in `pyproject.toml`):

```ini
[pytest]
mockkit_offline = true
```

This refuses any real AWS call, so a unit test can never reach a real account. A Region and AWS keys need no setup: a
test without them gets `us-east-1` and fake keys, and what you set yourself stays
([details](reference.md#region-and-keys)). Environment variables your code reads go on the marker: `env={"ORDERS_TABLE": "orders"}`.

Not sure whether you need a stub, moto or no mock at all? [Which mock, when](which-mock.md) is one page.

## 3. Write the first stub and test

`tests/mocks/order_found.json`:

```json
{
  "aws": [
    {"service": "dynamodb", "operation": "GetItem", "plain": true,
     "match": {"Key": {"pk": "ORDER#o-1"}},
     "response": {"Item": {"pk": "ORDER#o-1", "status": "NEW"}}}
  ]
}
```

`tests/test_orders.py`:

```python
import pytest

from app import orders


@pytest.mark.mockkit("mocks/order_found.json")
def test_get_order():
    assert orders.get_order("o-1")["status"] == "NEW"
```

Run `uv run pytest`. The marker is enough to turn the mocks on. Take the `mockkit` fixture as an argument when the test
needs the HTTP server's URL (`mockkit.url`) or the call log (`mockkit.aws.calls`, `mockkit.http.calls`).

## 4. Know what fails a test

| Check | When | Example message |
|---|---|---|
| Stub does not fit the AWS model | the file loads | `response does not fit the botocore shape of dynamodb.GetItem` |
| Unknown operation or error code | the file loads | `dynamodb has no operation 'GetItems'; did you mean ['GetItem', …]` |
| A call matches no stub | the call | `match.Key.pk.S: stub wants 'SKU#kettle', request has 'kettle'` |
| A stub was never used | teardown | `unused stub order_found.json#aws[0]` |
| An HTTP call matched nothing | teardown | `no stub matched HTTP GET /v1/parcels/ZX1 query={}` |
| A request breaks the OpenAPI contract | teardown | `request POST /v1/labels breaks the contract: body at weight_g: …` |

> [!NOTE]
> `@pytest.mark.mockkit("file.json", strict=False)` turns off the teardown checks (unused stubs, unmatched calls,
> contract violations), for files shared by several tests. An AWS call that has no stub still fails the test, and
> load-time checks always run.

## Next

- One worked example in one page: [a Python test with a JSON mock file](python-tests.md); with no Python test at all: [tests written in JSON](cases.md).
- Let mockkit write the stubs for you: [setting up a test quickly](setup.md) (`pytest --mockkit-fill`).
- Keep setup and end checks out of the test: [the start and the end of a test](auto.md).
- See [which AWS services work](services.md).

- Copy a recipe from the [cookbook](cookbook.md).
- Look up a key in the [reference](reference.md).
- Record real responses instead of writing them: [recording](recording.md).
