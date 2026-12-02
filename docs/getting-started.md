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
├── conftest.py            # fake AWS credentials and the env vars your code reads
├── mocks/                 # one JSON file per scenario, named after the behaviour
│   ├── order_found.json
│   └── payment_declined.json
└── test_orders.py
```

A minimal `conftest.py`, so a unit test can never reach a real account:

```python
import pytest


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
```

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
> contract violations), for files shared by several tests. Load-time checks always run.

## Next

- Copy a recipe from the [cookbook](cookbook.md).
- Look up a key in the [reference](reference.md).
- Record real responses instead of writing them: [recording](recording.md).
