# Reference

A mock file is one JSON object. Every key below is checked when the file loads; an unknown key fails with the list of
allowed ones.

## Top level

| Key | Type | Meaning |
|---|---|---|
| `aws` | list | AWS stubs, tried in order |
| `http` | list | HTTP stubs, tried in order |
| `openapi` | path | Contract for the `http` stubs (relative to the file): stub responses are checked on load, requests at teardown |
| `description` | string | Free text |
| `$schema` | string | Ignored; allowed for editors |

## AWS stubs (`"aws": [...]`)

| Key | Type | Meaning |
|---|---|---|
| `service` | string | boto3 service name: `dynamodb`, `lambda`, `s3`, `textract`, … |
| `operation` | string | API operation: `GetItem`, `Invoke`, … (did-you-mean on a typo) |
| `match` | object | Partial match on the request parameters (see [matching](#matching)) |
| `response` | object | The parsed response as JSON. Timestamps as ISO strings, blobs as base64 or inline JSON, streams (Lambda `Payload`, S3 `Body`) as JSON, text, or `{"$b64": …}` |
| `error` | object | `code`, `message`, `status` (default 400), `extra` (modeled fields such as `Item`), `unmodeled: true` for real codes the model lacks |
| `plain` | bool | DynamoDB items, keys and values in plain JSON; `null` becomes `{"NULL": true}` |
| `times` | int ≥ 1 | Serve at most N times; with file order this makes sequences |
| `response_file` + `merge` | path + object | Load a response from a file and apply an RFC 7386 merge patch (`null` deletes) |
| `from_document` + `features` | path + list | Textract `AnalyzeDocument`, `DetectDocumentText`, `GetDocumentAnalysis`, `GetDocumentTextDetection` built from a .docx or PDF |
| `description` | string | Free text |

Use exactly one of `response`, `error`, `from_document`, `response_file`.

> [!NOTE]
> A stubbed error goes through botocore's own retry decision (all three retry modes). Throttle-then-success ends in
> success after two calls, as against AWS; the backoff sleep is skipped. On async clients (aiobotocore, aioboto3) stubbed
> errors are raised without the retry step.

## HTTP stubs (`"http": [...]`)

| Key | Type | Meaning |
|---|---|---|
| `method` | string | `GET` (default), `POST`, … |
| `path` | string | `/users/{id}`: one path segment per placeholder |
| `match` | object | `query`, `headers` (case-insensitive), `json` (subset), `json_exact`, `body_contains`, `sigv4_service` (`es`, `aoss`, …; also presigned URLs) |
| `status` | int | Default 200 |
| `json` / `text` / `body_b64` | any | The body; one of them |
| `headers` | object | Response headers; `Content-Length` and hop-by-hop headers are dropped |
| `delay` | number | Seconds before answering (client timeouts) |
| `fault` | string | `connection_reset` (TCP reset) or `empty_response`: the client sees a connection error |
| `template` | bool | Fill `{{path.x}}`, `{{query.x}}`, `{{json.a.b}}` from the request; a string that is one placeholder keeps the value's type |
| `times`, `response_file` + `merge`, `description` | | As for AWS stubs |

Point your code at `mockkit.url` (from the fixture) through its configuration or environment. Gzip request bodies
(`Content-Encoding: gzip`) are unpacked before matching.

## Matching

| Form | Matches when |
|---|---|
| `{"a": 1}` | the request has `a` equal to 1; other keys are ignored |
| `[x, y]` | the list has exactly two items matching `x` and `y` |
| `{"$regex": "^abc"}` | the string matches the pattern (`re.search`) |
| `{"$exists": false}` | the key is absent (`true`: present) |
| `true` | `true` only; `1` does not match |

Requests are compared in JSON form: bytes as JSON or base64, datetimes as ISO strings. A call with no matching stub
fails with the first difference for each candidate stub.

## pytest

| Item | Meaning |
|---|---|
| `@pytest.mark.mockkit("a.json", "b.json", strict=True)` | Files relative to the test file. Closest marker first: a test's own file wins over a module's. `strict=False` skips the teardown checks |
| `mockkit` fixture | The active `Kit`: `.url`, `.aws.calls`, `.http.calls`, `.load(file)` |
| `--mockkit-record` | Send AWS calls to real AWS and write them into the test's file; refused when `CI` is set unless `MOCKKIT_ALLOW_RECORD=1` |

## Python API

| Object | Use |
|---|---|
| `AwsMock(entries, record=False)` | Context manager with inline AWS stubs; mocks nest, the innermost answers first |
| `HttpMock(entries)` | Local HTTP server (`.start()`, `.url`, `.stop()`, `.calls`, `.unmatched`) |
| `Kit(*files, base=".", record=False, strict=True)` | Both, from files; `verify()` runs the teardown checks |
| `MockError` | Raised for every stub problem (subclass of `AssertionError`) |

## CLI

| Command | Does |
|---|---|
| `mockkit check FILE [--spec SPEC]` | AWS stubs against botocore models; HTTP stubs against the contract |
| `mockkit openapi SPEC -o FILE [--seed N]` | One HTTP stub per operation: the spec's example, else seeded values |
| `mockkit fake SCHEMA [--pointer P] --count N --cache FILE [--hint H] [--model M] [--refresh]` | Records from OpenAI, cached ([fake data](fake-data.md)) |
