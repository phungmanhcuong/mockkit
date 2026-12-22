# Reference

A mock file is one JSON object. Every key below is checked when the file loads; an unknown key fails with the list of
allowed ones, and a key given twice in one object fails with its place (JSON readers keep only the last one).

## Top level

| Key | Type | Meaning |
|---|---|---|
| `aws` | list | AWS stubs, tried in order |
| `http` | list | HTTP stubs, tried in order |
| `openapi` | path | Contract for the `http` stubs (relative to the file): stub responses are checked on load, requests at teardown |
| `require_sigv4` | string | A service signing name (`es`, `aoss`, `s3`): an HTTP request that is not signed for it gets a 403 and fails the test ([signatures](opensearch.md#verifying-the-signature)) |
| `sigv4_credentials` | object | `access_key`, `secret_key` and optional `session_token` of the test: signatures and presigned URLs are verified with them |
| `opensearch` | object | `serverless` (`true`, `search`, `timeseries`, `vectorsearch`): refuse what [OpenSearch Serverless](opensearch.md#opensearch-serverless) does not have. `store` (`true` or index → id → document): [keep documents](opensearch.md#a-store-for-versions-and-points-in-time), sequence numbers and points in time |
| `description` | string | Free text |
| `$schema` | string | For editors, see [editor help](#editor-help) |
| `env` | object | Environment variables for the test; `{url}`, `{queue.NAME}`, `{topic.NAME}` are filled in ([start and end](auto.md#env)) |
| `resources` | object | `tables`, `queues`, `topics`, `buckets` made in moto when the test starts ([start and end](auto.md#resources)) |
| `expect` | object | `queues`, `tables`, `buckets`, `calls` checked when the test body has passed ([start and end](auto.md#expect)). An empty one is refused: it checks nothing |

## AWS stubs (`"aws": [...]`)

| Key | Type | Meaning |
|---|---|---|
| `service` | string | boto3 service name: `dynamodb`, `lambda`, `s3`, `textract`, … |
| `operation` | string | API operation: `GetItem`, `Invoke`, … (did-you-mean on a typo) |
| `match` | object | Partial match on the request parameters (see [matching](#matching)) |
| `response` | object | The parsed response as JSON. Only the fields your code reads are needed; a wrong type or an unknown field is refused. Timestamps as ISO strings, blobs as base64 or inline JSON, streams (Lambda `Payload`, S3 `Body`) as JSON, text, or `{"$b64": …}`. An event stream (Bedrock `stream`, S3 Select `Payload`) is a list of events, each an object with one key; an event that is an error is raised when the code reaches it |
| `error` | object | `code`, `message`, `status` (default 400), `extra` (modeled fields such as `Item`), `unmodeled: true` for real codes the model lacks |
| `plain` | bool | DynamoDB items, keys and values in plain JSON; `null` becomes `{"NULL": true}` |
| `times` | int ≥ 1 | Serve at most N times; with file order this makes sequences |
| `idempotent` | string | The request parameter that names a start, `"ClientRequestToken"`: a call with a value seen before gets the same answer again (not counted by `times`), and with other parameters the error `IdempotentParameterMismatchException`. For operations that have this error |
| `paged` | object | `{"list": "Blocks", "size": 1000}`: serve this list of the response in pages of the request's `MaxResults` (`size` at most, and without it), with a `NextToken`. For operations that take both |
| `response_file` + `merge` | path + object | Load a response from a file and apply an RFC 7386 merge patch (`null` deletes) |
| `from_document` + `features` | path + list | Textract `AnalyzeDocument`, `DetectDocumentText`, `GetDocumentAnalysis`, `GetDocumentTextDetection` built from a .docx or PDF |
| `remember` | object | Name → path in the request; later stubs use `${name}` ([flows](flows.md#own-stubs)) |
| `lenient` | bool | `true`: the stub may stay unused; `times` still applies ([Mockito](mockito.md#lenient-and-name)) |
| `name` | string | Shown in messages and `mockkit.calls`; `verify(stub=name)`; unique in a test |
| `description` | string | Free text |

Use exactly one of `response`, `error`, `from_document`, `response_file`.

> [!NOTE]
> A waiter (`client.get_waiter(...)`) does not sleep between tries while a mock is on, so a stubbed
> "CREATING, then ACTIVE" takes no time. While `--mockkit-record` talks to real AWS, the real delay stays.

> [!NOTE]
> A stubbed error goes through botocore's own retry decision (all three retry modes). Throttle-then-success ends in
> success after two calls, as against AWS; the backoff sleep is skipped, and `mockkit.calls` keeps how long it would have
> been (`.waited`). On async clients (aiobotocore, aioboto3) stubbed
> errors are raised without the retry step.

## HTTP stubs (`"http": [...]`)

| Key | Type | Meaning |
|---|---|---|
| `method` | string | `GET` (default), `POST`, … |
| `path` | string | `/users/{id}`: one path segment per placeholder |
| `match` | object | `query`, `headers` (case-insensitive), `json` (subset), `json_exact`, `body_contains`, `ndjson` (a body of JSON lines, matched line by line; `_bulk`, `_msearch`), `sigv4_service` (`es`, `aoss`, …; also presigned URLs), `sigv4_region` |
| `status` | int | Default 200 |
| `json` / `text` / `body_b64` | any | The body; one of them |
| `headers` | object | Response headers; `Content-Length` and hop-by-hop headers are dropped |
| `delay` | number | Seconds before answering (client timeouts) |
| `fault` | string | `connection_reset` (TCP reset) or `empty_response`: the client sees a connection error |
| `template` | bool | Fill `{{path.x}}`, `{{query.x}}`, `{{json.a.b}}` from the request; a string that is one placeholder keeps the value's type |
| `bulk_errors` | list | For a `_bulk` stub without `items`, which mockkit [computes](opensearch.md#_bulk-and-_msearch): the actions that fail, `{"id": …}` or `{"at": 0}` with `status` and `error` |
| `times`, `response_file` + `merge`, `remember`, `lenient`, `name`, `description` | | As for AWS stubs |

Point your code at `mockkit.url` (from the fixture) through its configuration or environment. Gzip request bodies
(`Content-Encoding: gzip`) are unpacked before matching.

## MySQL stubs (`"mysql": [...]`, `"mysql_server": {...}`)

Keys, the settings of the server and how to point code at it: [MySQL](mysql.md). `env` takes `{mysql_host}`,
`{mysql_port}` and `{mysql_url}`, and `{mysql_reader_host}`, `{mysql_reader_port}` and `{mysql_reader_url}` for a second
endpoint with the other role. A write that nothing commits fails the test
([transactions](mysql.md#transactions-a-missing-commit-fails-the-test)).

## Matching

| Form | Matches when |
|---|---|
| `{"a": 1}` | the request has `a` equal to 1; other keys are ignored |
| `[x, y]` | the list has exactly two items matching `x` and `y` |
| `{"$regex": "^abc"}` | the pattern is found anywhere in the string (`re.search`); `^` and `$` tie it to the start and the end. `$` also fits before a line break at the very end; `\\Z` does not. An empty pattern is refused |
| `{"$json": {...}}` | the string holds JSON that matches (other keys are ignored; in the `output` of a [JSON case](cases.md#operators-in-output) it is exact) |
| `"${name}"` | equal to what an earlier stub remembered |
| `{"$exists": false}` | the key is absent (`true`: present, whatever its value). Only `true` and `false` are allowed |
| `{"$unordered": [x, y]}` | the list has the same items in any order, each paired with one request item; with `plain`, it matches a DynamoDB list (`L`) or set (`SS`, `NS`) |
| `true` | `true` only; `1` does not match |

Requests are compared in JSON form: bytes as JSON or base64, datetimes as ISO strings. A call with no matching stub
fails with the first difference for each candidate stub.

## pytest

| Item | Meaning |
|---|---|
| `@pytest.mark.mockkit` with no file | The test's own file is used when it exists: `mocks/<test file>/<test>.json` next to the test file (`<Class>__<test>.json` for a method). A JSON file in that folder that no test uses is an error ([start and end](auto.md)) |
| ini `mockkit_auto` | `true`: the mocks are on for every test, marker or not. A test with no file has no stubs |
| `@pytest.mark.no_mockkit` | With `mockkit_auto`: leave this test, class or module without the mocks |
| ini `mockkit_mocks_dir` | The folder name used above (default `mocks`) |
| ini `mockkit_aws` / marker `aws=False` | `false`: AWS stubs off, AWS calls left to another tool such as a service simulator ([stories with a simulator](writing-stories.md#stories-with-a-service-simulator)) |
| `@pytest.mark.mockkit("a.json", "b.json", strict=True)` | Files relative to the test file. Closest marker first: a test's own file wins over a module's. `strict=False` skips the teardown checks; `moto=["dynamodb"]` lets [moto](flows.md#moto) answer calls no stub matches |
| `mockkit` fixture | The active `Kit`: `.url`, `.calls`, `.verify(...)`, `.in_order(...)`, `.answer(...)`, `.load(file)`, `.memory.values`; with moto `.table(...)`, `.queue(...)`, `.bucket(...)`, `.topic(...)`, `.stream(...)`, and between them `.subscription(...)`, `.rule(...)`, `.notification(...)` ([routing](flows.md#routing-subscriptions-rules-and-notifications)) |
| ini `mockkit_settle` | Seconds the end check waits for late calls while a stub is unused (default `1.0`; `0` does not wait) |
| `env={"PAY_URL": "{url}"}` on the marker | Environment variables for the test; `{url}` is replaced with the HTTP server's address. The closest marker wins; the old values come back after the test |
| `tls=True` on the marker (`HttpMock(tls=True)`) | The HTTP server speaks HTTPS with a certificate for `127.0.0.1` and `localhost`, signed by a throwaway CA. `{ca}` in `env=` (or `mockkit.http.ca_cert`) is the CA's PEM file; give it to the client so it checks the certificate ([OpenSearch guide](opensearch.md#https-and-tls)) |
| `require_sigv4=`, `sigv4_credentials=`, `opensearch=` on the marker (also `Kit`, `HttpMock`) | The mock file's keys of the same name; the marker wins over a file |
| ini `mockkit_offline` | `true`: fake AWS keys and a fake account id, no AWS profile or other credential source, and any AWS call to a host that is not local is refused, from before the root `conftest.py` is imported. Off with `--mockkit-record` |
| `--mockkit-fill` | At the end of each test, write a stub to start from for every call no stub answered into the test's first mock file (created if missing). Stubs already there are never changed; see [setup](setup.md) |
| `--mockkit-record` | Send AWS calls to real AWS and write them into the test's file; refused when `CI` is set unless `MOCKKIT_ALLOW_RECORD=1` |

## Python API

| Object | Use |
|---|---|
| `AwsMock(entries, record=False)` | Context manager with inline AWS stubs; mocks nest, the innermost answers first |
| `HttpMock(entries)` | Local HTTP server (`.start()`, `.url`, `.stop()`, `.calls`, `.unmatched`) |
| `Kit(*files, base=".", record=False, strict=True, settle=1.0)` | Both, from files; `verify()` with no arguments runs the teardown checks |
| `kit.calls` | Every AWS and HTTP call of the test, as `Call` objects (`.seq`, `.kind`, `.target`, `.stub`, `.request`, `.thread`), in order. An SDK's own retries are calls too: `.attempt` is 1, 2, 3, …, and `.waited` the seconds the SDK would have slept so far. "Gave up after 3 attempts, about 3 seconds": `kit.calls[-1].attempt == 3 and kit.calls[-1].waited <= 3` |
| `kit.clock` | The clock of the test: `.now()`, `.advance(minutes=15)`, `.set(datetime)`, `with .frozen(using=None):` for the code under test ([time](flows.md#time)) |
| `kit.verify(target, *, stub=None, times=None, at_least=None, at_most=None, match=None, plain=False, timeout=None, after=None)` | How often a call happened; no count = exactly once; returns the calls ([Mockito](mockito.md#verify-how-often)) |
| `kit.in_order(*steps)` | Targets or `Call`s happened in this order; a target called more than once must be narrowed down |
| `kit.answer(target, fn, *, plain=False, match=None, times=None, lenient=False, name=None)` | Answer an AWS call with `fn(request)` ([Mockito](mockito.md#answer-one-function-instead-of-many-stubs)) |
| `kit.mysql` | The MySQL server: `.committed`, `.rolled_back`, `.failover()`, `.drop_connections()`, `.down()`, `.reader` ([MySQL](mysql.md)) |
| `kit.invoke(handler, event, *, function_name=None, timeout=3.0)` | Call a Lambda handler as AWS does; an HTTP request gives a checked `Response` ([requests](event-sources.md#a-request-and-its-answer)) |
| `mockkit.sources` | Events for a handler: `rest_api`, `http_api`, `function_url`, `alb`, `dynamodb_stream`, `kinesis`, `s3`, `s3_test_event`, `scheduled_rule`, `scheduler` ([table](event-sources.md)) |
| `MockError` | Raised for every stub problem (subclass of `AssertionError`) |

## Long jobs: `mockkit.jobs`

Each function returns stubs for `kit.load_doc({"aws": [...]})` (the `mockkit` fixture is a `Kit`), or for a mock file. The
test says which statuses the job goes through; the last one repeats.

| Function | Answers |
|---|---|
| `execution(("RUNNING", "SUCCEEDED"), output=...)` | Step Functions `StartExecution`, then `DescribeExecution`. `output` comes with `SUCCEEDED` only (`null` when you give none), `error=` and `cause=` with `FAILED`. Statuses that end with `ABORTED` also answer `StopExecution` |
| `sync_execution("SUCCEEDED", output=...)` | `StartSyncExecution` of an Express state machine. A failed execution is [also a 200 answer](https://docs.aws.amazon.com/step-functions/latest/apireference/API_StartSyncExecution.html), with `status`, `error` and `cause` |
| `textract_job(kind, ("IN_PROGRESS", "SUCCEEDED"), blocks=[...])` | Textract `Start...` and `Get...`. `kind` is `"analysis"`, `"detection"`, `"expense"` or `"lending"`; `blocks` is the list the job returns |

- **Two jobs in one test**: call the function twice and give each its own `name=` or `arn=` (Step Functions) or `job_id=`
  (Textract). Each answers one start, in order; one start more than jobs fails with "used up".
- **`name=`**: the name your code gives the execution. The start must send it, and the ARN ends with it. The same name
  started again fails with "used up"; AWS answers [the same execution or `ExecutionAlreadyExists`](https://docs.aws.amazon.com/step-functions/latest/apireference/API_StartExecution.html),
  so write a stub for the one you mean.
- **Token**: a Textract start with a `ClientRequestToken` seen before returns
  [the same `JobId`](https://docs.aws.amazon.com/textract/latest/dg/API_StartDocumentAnalysis.html); with other parameters
  it is `IdempotentParameterMismatchException`.
- **Pages**: a `Get...` without `NextToken` always starts at the first page. A page holds `MaxResults` items, at most
  [1,000 blocks](https://docs.aws.amazon.com/textract/latest/dg/API_GetDocumentAnalysis.html),
  [20 expense documents](https://docs.aws.amazon.com/textract/latest/dg/API_GetExpenseAnalysis.html) or
  [30 lending results](https://docs.aws.amazon.com/textract/latest/dg/API_GetLendingAnalysis.html).

> [!NOTE]
> These stubs test the code that starts a job and waits for it. They do not run a state machine. To test the state machine
> itself (choices, retries, catches, input and output paths), use the TestState API of AWS: it
> [runs one state without creating a state machine](https://docs.aws.amazon.com/step-functions/latest/dg/test-state-isolation.html),
> can mock the service the state calls, and is what AWS names
> [instead of Step Functions Local](https://docs.aws.amazon.com/step-functions/latest/dg/sfn-local.html). It is a call to
> real AWS, so it belongs with the [conformance suite](conformance.md), not in a unit test.

## Stubs to paste

A call that has no stub fails with one to start from. The request is filled in; text over 400 characters, binary data
and fields named like secrets become `{"$exists": true}`, random ids and timestamps become a `$regex`, and JSON text becomes
`{"$json": ...}`. The answer is left as `{"$todo": ...}`, which lists the answer's field names, and a stub that still
holds `$todo` does not load. A failed test shows the stub for an HTTP call nothing answered under the traceback.

> [!IMPORTANT]
> Check the request before you paste it: if the code sends something wrong, the printed stub holds the same mistake.
> Only the printed stub hides secrets; the `params:` line of the error shows the request as sent.

## CLI

| Command | Does |
|---|---|
| `mockkit check FILE [--spec SPEC]` | AWS stubs against botocore models; HTTP stubs against the contract |
| `mockkit openapi SPEC -o FILE [--seed N]` | One HTTP stub per operation: the spec's example, else seeded values |
| `mockkit fake SCHEMA [--pointer P] --count N --cache FILE [--hint H] [--model M] [--refresh]` | Records from OpenAI, cached ([fake data](fake-data.md)) |
| `mockkit schema` | Print the JSON Schema of mock files |

## Editor help

For [tests written in JSON](cases.md), `mockkit schema --cases` prints the schema of `*.cases.json` files.

Editors that read JSON Schema (such as VS Code) suggest keys and mark unknown ones. Save the schema once and name it in
a mock file, relative to that file:

```bash
mockkit schema > mocks/mock-file.schema.json
```

```json
{"$schema": "./mock-file.schema.json", "aws": []}
```

The schema covers mockkit's own keys. What goes inside `match` and `response` is checked against botocore on load.
