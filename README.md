<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="mockkit" src="docs/assets/logo-light.svg" width="300">
  </picture>
</p>

<p align="center"><em>Mock AWS and HTTP responses in pytest from JSON files, checked against the real API models.</em></p>

<p align="center">
  <a href="https://github.com/phungmanhcuong/mockkit/actions/workflows/tests.yml"><img src="https://github.com/phungmanhcuong/mockkit/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/python-3.10%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white" alt="Python 3.10 | 3.13 | 3.14">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
  <img src="https://img.shields.io/badge/types-mypy%20strict-2A6DB2" alt="mypy strict">
</p>

---

mockkit is a small pytest plugin. One JSON file per test describes what AWS and HTTP services answer. Your code
runs unchanged: boto3 clients (sync and async) and any HTTP client get the answers from the file, with no AWS account
and no network.

## Highlights

| | |
|---|---|
| 🧩 **Any boto3 service** | One format for all. A test walks all 19,385 operations of 434 services; [99.8% pass](docs/services.md) |
| ⚙️ **Start and end done for you** | The mock file is found by the test's name, sets up env, tables and queues, and checks them [at the end](docs/auto.md) |
| ✅ **Stubs checked on load** | Keys, types, operations and error codes are checked against botocore's own models |
| 🕵️ **Weak tests fail** | A test that checks nothing, and a request that no test of the run looks at ([which mock, when](docs/which-mock.md)) |
| 🔁 **Real retry behaviour** | A stubbed throttle goes through botocore's retry decision, as it would against AWS |
| 🌐 **HTTP on a real server** | `requests`, `httpx`, `urllib3`, `opensearch-py`: anything that opens a socket |
| 📜 **OpenAPI contracts** | Generate stubs from a spec; check stub responses *and* your requests against it |
| 🎥 **Record from AWS** | Replay real responses offline; secrets redacted, account ids masked |
| 📄 **Textract from documents** | Real-shaped `Blocks` from a .docx or PDF, via [aws-textract-simulator](https://github.com/phungmanhcuong/aws-textract-simulator) |
| 💥 **Faults and templates** | Connection resets, timeouts, and responses that echo the request |
| 📖 **Tests as documentation** | `story.given / when / then` in plain pytest; the suite writes a [living document](docs/stories.md) |
| 🔗 **Whole flows** | Place → pack → ship in one test; subscriptions, filters and rules decide who gets a message; a broken link is [named](docs/flows.md) |
| ⛈️ **Rough weather** | `--mockkit-weather=rough`: duplicates, stale reads, partial batches, throttles, as AWS may do them; correct code still [passes](docs/weather.md) |
| 🚫 **Limits and permissions** | Requests over [AWS limits](docs/limits.md) and calls the role's [policy](docs/permissions.md) does not allow get AWS's own error |
| 📋 **Stubs written for you** | `pytest --mockkit-fill` writes a stub for each call that has none; you type only the answers ([setup](docs/setup.md)) |
| 🔎 **OpenSearch, every protocol** | REST, `_bulk` / `_msearch` NDJSON, scroll, SQL and PPL, SigV4 (`es`, `aoss`), HTTPS with a real CA, errors, async, and the AWS control plane ([guide](docs/opensearch.md)) |
| 🐬 **MySQL and AWS MySQL** | A MySQL server on 127.0.0.1 for PyMySQL, mysql-connector, SQLAlchemy, aiomysql (text and prepared, TLS, native / sha2 / IAM-token auth), plus RDS and Aurora answers: control plane, Data API, Secrets Manager ([guide](docs/mysql.md)) |
| 🔍 **Mockito-style checks** | `verify("POST /v1/refunds")`, `in_order(...)`, waits for calls from other threads, [and more](docs/mockito.md) |

## Installation

```bash
uv add --dev "mockkit @ git+https://github.com/phungmanhcuong/mockkit"
# with Textract stubs:
uv add --dev "mockkit[textract] @ git+https://github.com/phungmanhcuong/mockkit"
```

## A 30-second example

The code under test reads stock from DynamoDB:

<!-- function: examples/howto/inventory.py::get_stock -->
```python
def get_stock(sku: str) -> int | None:
    item = _table().get_item(Key={"pk": f"SKU#{sku}"}).get("Item")
    return int(item["qty"]) if item else None
```

The answer it should get lives in a JSON file next to the test:

<!-- file: examples/howto/mocks/01_stock_found.json -->
```json
{
  "description": "GetItem returns an item. `plain: true` lets you write DynamoDB items as plain JSON.",
  "aws": [
    {
      "service": "dynamodb",
      "operation": "GetItem",
      "plain": true,
      "match": {"TableName": "inventory", "Key": {"pk": "SKU#kettle"}},
      "response": {"Item": {"pk": "SKU#kettle", "qty": 12, "name": "Kettle"}}
    }
  ]
}
```

The test only names the file:

<!-- function: examples/howto/test_howto.py::test_get_stock -->
```python
@pytest.mark.mockkit("mocks/01_stock_found.json")
def test_get_stock():
    assert inventory.get_stock("kettle") == 12
```

If the code builds the key wrong, no stub matches and the test fails with the first difference:
`match.Key.pk.S: stub wants 'SKU#kettle', request has 'kettle'`. A stub that is never used also fails the test.

> [!TIP]
> The [cookbook](docs/cookbook.md) has 26 recipes like this one: errors, pagination, Lambda, Textract, retries,
> OpenSearch, third-party APIs, contracts, faults. Each one is a test that runs in CI.

For a short answer the test needs no file:

<!-- function: examples/which/test_which.py::test_what_the_payment_service_is_asked -->
```python
def test_what_the_payment_service_is_asked(mockkit):
    mockkit.stub("POST /v1/refunds", {"json": {"order": "o-1", "cents": 1990}}, {"status": "paid"})
    assert paybacks.refund(ORDER) == "paid"
```

A test that would not notice a mistake fails too: one that checks nothing, or a request that no test looks at.
[Which mock, when](docs/which-mock.md) is one page, with rules to copy for coding agents.

## Tests that read as documentation

Write the same test in business words. Stubs are named after the fact they make true:

<!-- function: examples/stories/test_stock.py::test_customer_cannot_reserve_more_than_in_stock -->
```python
def test_customer_cannot_reserve_more_than_in_stock(story):
    """A customer cannot reserve more kettles than are in stock."""
    story.given("12 kettles are in stock", stub="stock/kettles_12_cannot_cover_50")
    reservation = story.when("the customer reserves 50 kettles", inventory.reserve, "kettle", 50)
    with story.then("the reservation is refused as out of stock"):
        assert reservation.raised(inventory.OutOfStock)
```

A failure names the business step, and `pytest --mockkit-stories=docs/stories.md` turns the suite into a
[document](docs/stories.md) that product owners and QA can read: features, scenarios, ✅ / ❌, examples tables.
Guide: [Writing stories](docs/writing-stories.md).

## How it works

```mermaid
flowchart TB
    C["your code"] -->|"boto3 call (sync or async)"| B["botocore"]
    C -->|"HTTP call"| S["local server · 127.0.0.1"]
    B -->|"before-call event"| K{{"mockkit"}}
    S --> K
    J[("mocks/x.json<br/>checked on load")] --> K
    K -->|"answer from the file<br/>(botocore still validates, retries, raises)"| C
    K -.->|"at teardown"| R(["unused stubs · unmatched calls · contract breaks"])
```

botocore still validates the request, runs the DynamoDB resource layer and raises modeled exceptions; mockkit only
supplies the response. Details: [how it works](docs/how-it-works.md).

## How it compares

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/comparison-dark.svg">
    <img alt="Bar chart: planted bugs caught per tool on the same service" src="docs/assets/comparison-light.svg">
  </picture>
</p>

<p align="center"><em>Same service, same 7 planted bugs, 11 tools. Many tools cover only AWS or only HTTP by design;
"out of reach" counts those scenarios. Method and numbers: <a href="docs/comparison.md">comparison</a>.</em></p>

## Documentation

| Guide | What is in it |
|---|---|
| [Getting started](docs/getting-started.md) | Install, first test, project layout |
| [Setting up a test quickly](docs/setup.md) | One ini line instead of a conftest; mockkit writes the stub files, you fill in the answers |
| [Code without tests](docs/legacy.md) | Where to test old code first (`mockkit scan`), and how to get past fixed addresses, globals and the clock without changing it |
| [The start and the end of a test](docs/auto.md) | No marker and no setup lines: the mock file is found by name, creates tables and queues, and checks them at the end |
| [Which mock, when](docs/which-mock.md) | No mock, a stub, moto or a check of what was sent; tests that would not notice a mistake; rules for coding agents |
| [Which AWS services work](docs/services.md) | Every operation of every service, checked by a test; what a stub does not cover |
| [Testing a whole flow](docs/flows.md) | Steps that depend on each other: messages, routing, timing, memory, moto |
| [Requests, streams and schedules](docs/event-sources.md) | Events for a Lambda handler: API Gateway, function URL, load balancer, DynamoDB Streams, Kinesis, schedules, S3 |
| [Rough weather](docs/weather.md) | Run your tests once more with duplicates, stale reads, partial batches and throttles |
| [Service simulators instead of moto](docs/simulators.md) | DynamoDB, SQS, SNS and S3 as recorded on AWS, under the same stubs, permissions and weather |
| [What is not tested](docs/not-tested.md) | What rests on documentation or a choice, how to test it, and what it would change |
| [Permissions](docs/permissions.md) | Test a missing IAM permission, the role of each function, another Region or account |
| [Races](docs/races.md) | Several functions at the same moment, held at the point where it matters |
| [AWS limits](docs/limits.md) | Which requests are refused as AWS refuses them, and how to switch it off |
| [Coming from Mockito](docs/mockito.md) | How often and in what order calls happened; lists in any order; answer functions |
| [Writing stories](docs/writing-stories.md) | Given / When / Then tests and the living document |
| [Cookbook](docs/cookbook.md) | 26 tested recipes, each with the bug its test catches |
| [Reference](docs/reference.md) | Every JSON key, the CLI and the pytest options |
| [How it works](docs/how-it-works.md) | The botocore hook, the HTTP server, retries, teardown checks |
| [OpenSearch](docs/opensearch.md) | Which protocols work, response builders, NDJSON matching for `_bulk` and `_msearch` |
| [MySQL and AWS MySQL](docs/mysql.md) | Which protocols work, stub keys, TLS, authentication plugins, RDS, Aurora and the Data API |
| [A Python test with a JSON mock file](docs/python-tests.md) | The code, a short test, and the JSON file that answers its AWS and web calls: one worked example |
| [Tests written in JSON](docs/cases.md) | `*.cases.json`: input, expected output and the mock file of each case, no Python test needed |
| [Mock files in Jsonnet](docs/jsonnet.md) | Variables, functions, loops and imports: one file for many variants, 120 rows from one line |
| [Conformance with real AWS](docs/conformance.md) | One case body against real AWS and mockkit: snapshots, known differences, which rules are verified |
| [Recording](docs/recording.md) | Record real AWS responses; redaction; HTTP recording with VCR |
| [OpenAPI](docs/openapi.md) | Generate stubs from a spec; response and request checks |
| [Fake data](docs/fake-data.md) | Realistic records from OpenAI, cached in a file |
| [Comparison](docs/comparison.md) | Head-to-head with moto, Stubber, placebo, responses, VCR and others |

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the setup, the tests and how the
generated docs are rebuilt, and [the definition of done](docs/definition-of-done.md) for the checks that no change may bend. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

[Apache-2.0](LICENSE). Not affiliated with AWS, OpenAI or the OpenSearch Project; see [NOTICE](NOTICE).
