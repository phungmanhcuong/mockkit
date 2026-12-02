# mockkit

[![tests](https://github.com/phungmanhcuong/mockkit/actions/workflows/tests.yml/badge.svg)](https://github.com/phungmanhcuong/mockkit/actions/workflows/tests.yml)

Mock any boto3 call (DynamoDB, Lambda, Textract, OpenSearch control plane, any service) and any HTTP API
(third-party APIs, the OpenSearch data plane) from **JSON files**, in unit tests. Python 3.10+, pytest plugin.

- Stubs are checked against the real botocore models when they load: a typo in a key, a wrong type, an unknown
  operation or error code fails at once, with a "did you mean".
- HTTP stubs are served by a real local server (pytest-httpserver), so `requests`, `httpx`, `urllib3` and
  `opensearch-py` all work unchanged.
- Responses can be generated from an OpenAPI document, and every HTTP stub can be checked against that contract.
- Realistic fake records can come from an OpenAI model. They are cached to a JSON file, so tests never call the model.
- Textract responses can be built from a real `.docx`/PDF by [aws-textract-simulator](https://github.com/phungmanhcuong/aws-textract-simulator).

## Install

```bash
uv add --dev "mockkit @ git+https://github.com/phungmanhcuong/mockkit"
# with Textract stubs (from_document): "mockkit[textract] @ git+https://github.com/phungmanhcuong/mockkit"
```

## Start here: worked examples

`examples/howto/` is a small inventory service (`inventory.py`) and one short test per feature (`test_howto.py`),
each with its JSON file in `examples/howto/mocks/`: DynamoDB item / missing / error / pages, Lambda result and function
error, Textract from a document, a third-party API with a retry, OpenSearch search with a shared base response, stubs
generated from OpenAPI, inline stubs, and what a wrong stub looks like. Run them with `uv run pytest examples/howto -v`.

## One test, one JSON file

```python
@pytest.mark.mockkit("mocks/order_conflict.json")  # path relative to the test file
def test_duplicate_create_is_conflict():
    with pytest.raises(orders.Conflict):
        orders.create_order("o-1", "acme", Decimal("12.5"))
```

```json
{"aws": [{"service": "dynamodb", "operation": "PutItem", "plain": true,
          "match": {"Item": {"pk": "ORDER#o-1"}, "ConditionExpression": "attribute_not_exists(pk)"},
          "error": {"code": "ConditionalCheckFailedException", "message": "The conditional request failed"}}]}
```

The marker alone turns the mocks on; take the `mockkit` fixture when the test needs `mockkit.url` or the call log.
At teardown, an unused stub, an HTTP call that matched no stub, or a request that breaks the stub file's OpenAPI
contract fails the test (`strict=False` turns the first two off).

### AWS entries (`"aws": [...]`)

| key | meaning |
|---|---|
| `service`, `operation` | boto3 service name and API operation, e.g. `dynamodb` / `GetItem`, `lambda` / `Invoke` |
| `match` | partial match on the request parameters (dicts: subset; lists: item by item). Match what your code's correctness depends on |
| `response` | the parsed response, as JSON. Timestamps as ISO strings, blobs as base64 (or inline JSON), Lambda `Payload` as JSON or text |
| `error` | `{"code", "message", "status"(400), "extra"}`. `extra` holds modeled fields such as `Item` for ConditionalCheckFailed with ALL_OLD |
| `plain` | DynamoDB items/keys in plain JSON (`{"pk": "a"}`); converted to `{"S": "a"}` for you |
| `times` | serve this stub at most N times; entries are tried in order, so `times: 1` makes sequences (page 1, page 2, retry then success) |

A stubbed error goes through botocore's own retry decision, so `[ThrottlingException (times: 1), success]` ends in
success after two calls, as it does against AWS (checked against real botocore over HTTP for 7 retry configs); the
backoff sleep is skipped. Async clients (aiobotocore, aioboto3) are answered from the same stubs; there, stubbed errors
are raised without the retry step.
| `response_file` + `merge` | load a big response from a file and change a few fields (RFC 7386 merge patch: `null` deletes) |
| `from_document` (+ `features`) | Textract `AnalyzeDocument`, `DetectDocumentText`, `GetDocumentAnalysis`/`GetDocumentTextDetection` (pages + `NextToken`) built from the document |

### HTTP entries (`"http": [...]`)

`method`, `path` (`/users/{id}` templates), `match` (`query`, `headers`, `json` subset, `json_exact`, `body_contains`,
`sigv4_service` = `es` or `aoss`), `status`, `json` / `text` / `body_b64`, `headers`, `delay` (seconds, for
client timeouts), `fault` (`connection_reset` or `empty_response`: the client sees a connection error), `times`,
`response_file` + `merge`, and `template: true` to fill `{{path.x}}`, `{{query.x}}` and `{{json.a.b}}` from the request
(a string that is one placeholder keeps the value's type). Point your code at `mockkit.url` (fixture) through config or env.

### Record from real AWS

```bash
pytest tests/test_x.py --mockkit-record      # real calls; the test's first mock file gets an `aws` section
```

Recordings are stable JSON (sorted keys), 12-digit account ids become `123456789012`, and each recorded call replays
once, in order. Review the diff before you commit it, and record only from a sandbox account. For HTTP record/replay, use
pytest-recording (VCR.py).

## OpenAPI

```bash
mockkit openapi api.yaml -o mocks/api.json      # one stub per operation: the spec's example, else seeded values
mockkit check mocks/api.json                    # every HTTP stub vs the contract: path, method, status, schema, formats
```

A mock file with `"openapi": "path/to/spec"` is checked every time it loads, so contract drift fails the tests.

## Fake data from OpenAI (optional)

```bash
export OPENAI_API_KEY=...                       # read from the environment only, never written
mockkit fake api.yaml --pointer '#/components/schemas/Item' --count 5 --cache tests/fake/items.json --hint "warehouse items"
```

Structured Outputs (strict) with `gpt-6-luna` and reasoning effort `none` by default (`MOCKKIT_OPENAI_MODEL`,
`MOCKKIT_OPENAI_REASONING`). The records are validated against the original schema (formats included) before
they are cached. Commit the cache file. With `CI` set, a cache miss fails instead of calling the model.

## Limits

- `times` is an upper bound, not an exact count. Match operators are `$regex` and `$exists`.
- Stubs answer what you wrote; they do not run DynamoDB logic. For multi-step state (conditions, GSIs,
  transactions) use moto or DynamoDB Local, and keep JSON stubs for single responses, errors and services moto lacks
  (Textract AnalyzeDocument, the OpenSearch data plane).
- The local Lambda emulator (RIE) does not set `FunctionError`; real Lambda does. Write stubs from real recordings.

## What was learned from similar projects

mockkit was compared with moto, botocore's Stubber, placebo, responses, respx, pook, pytest-httpserver, kmock,
proxy_mock and pytest-recording on six shared scenarios, with planted bugs. Adopted, each with a test that fails on the
code before it: the marker alone activates the mocks (a forgotten fixture argument had sent calls to real AWS);
a 20 ms server stop (was 0.5 s per HTTP test; this suite went from 36 s to under 10 s); stubbed errors through
botocore's retry decision (from moto's design); async clients; request checks against the OpenAPI contract (from
Prism); connection faults (from WireMock); `json_exact` (from responses); response templating (from WireMock).

## Fidelity

`fidelity/record.py` runs the example app against real engines, records every AWS call with mockkit, replays the
recording offline and compares: on real AWS (DynamoDB, Lambda, Textract) and on DynamoDB Local, the Lambda Runtime
Interface Emulator and OpenSearch 3.10, every replay gave the same result as the live call (`fidelity/report_*.tsv`).
One measured difference worth knowing: the Lambda emulator does not set `FunctionError` when the handler raises; real
Lambda does.

## License

Apache-2.0. Not affiliated with AWS, OpenAI or the OpenSearch Project (see NOTICE).

