# Reference

A mock file is one JSON object. Every key below is checked when the file loads; an unknown key fails with the list of
allowed ones, and a key given twice in one object fails with its place (JSON readers keep only the last one).
The file can also be written in [Jsonnet](jsonnet.md).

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
| `include` | path or list | Files this one builds on; what it says itself wins ([include](auto.md#include)) |
| `env` | object | Environment variables for the test; `{url}`, `{queue.NAME}`, `{topic.NAME}` are filled in ([start and end](auto.md#env)) |
| `resources` | object | `tables`, `queues`, `topics`, `buckets` made in moto when the test starts ([start and end](auto.md#resources)) |
| `limits` | bool or `"warn"` | `false`: requests over documented AWS limits are answered; `"warn"`: answered with a warning ([limits](limits.md#switches)) |
| `deny` | list | IAM actions the code may not do: `action`, `resource` (default `"*"`), `lenient` ([permissions](permissions.md#deny)) |
| `policy` | object or path | An IAM policy document, or `{"file": ..., "values": {...}}` for a Terraform template; what it does not allow gets the service's access-denied error ([permissions](permissions.md#policy)) |
| `weather` | string or list | What AWS is allowed to do to the code: `"calm"`, `"rough"`, or effects by name, `["duplicate", "stale_read"]` ([weather](weather.md)) |
| `expect` | object | `queues`, `tables`, `buckets`, `calls` checked when the test body has passed ([start and end](auto.md#expect)). An empty one is refused: it checks nothing |

## AWS stubs (`"aws": [...]`)

| Key | Type | Meaning |
|---|---|---|
| `service` | string | boto3 service name: `dynamodb`, `lambda`, `s3`, `textract`, … |
| `operation` | string | API operation: `GetItem`, `Invoke`, … (did-you-mean on a typo) |
| `match` | object | Partial match on the request parameters (see [matching](#matching)) |
| `response` | object | The parsed response as JSON. Only the fields your code reads are needed; a wrong type or an unknown field is refused. Timestamps as ISO strings, blobs as base64 or inline JSON, streams (Lambda `Payload`, S3 `Body`) as JSON, text, or `{"$b64": …}`; `{"$b64": …}` gives bytes in every other blob field too, and `{"$file": "a.pdf"}` the bytes of a file, named from the mock file. An event stream (Bedrock `stream`, S3 Select `Payload`) is a list of events, each an object with one key; an event that is an error is raised when the code reaches it |
| `error` | object | `code`, `message`, `status` (default: the one AWS documents, [below](#the-status-of-an-error)), `extra` (modeled fields such as `Item`), `unmodeled: true` for real codes the model lacks |
| `plain` | bool | DynamoDB items, keys and values in plain JSON; `null` becomes `{"NULL": true}` |
| `times` | int ≥ 1 | Serve at most N times; with file order this makes sequences |
| `idempotent` | string | The request parameter that names a start, `"ClientRequestToken"`: a call with a value seen before gets the same answer again (not counted by `times`), and with other parameters the error `IdempotentParameterMismatchException`. For operations that have this error |
| `paged` | object | `{"list": "Blocks", "size": 1000}`: serve this list of the response in pages of the request's `MaxResults` (`size` at most, and without it), with a `NextToken`. For operations that take both |
| `response_file` + `merge` | path + object | Load a response from a file and apply an RFC 7386 merge patch (`null` deletes) |
| `from_document` + `features` | path + list | Textract `AnalyzeDocument`, `DetectDocumentText`, `GetDocumentAnalysis`, `GetDocumentTextDetection` built from a .docx or PDF |
| `remember` | object | Name → path in the request; later stubs use `${name}` ([flows](flows.md#own-stubs)) |
| `region` | string | Answer only calls signed for this Region. That is the client's own, except where AWS has one place for all: IAM, Route 53, CloudFront, Support and Billing count as `us-east-1` (China and GovCloud have their own). A `region` that a global service is not signed for is a note, not an error: a client with its own `endpoint_url` signs for the Region it was made with |
| `strict_pages` | bool | `true`: this stub is one page of a listing; see [pages](#pages) |
| `open_enums` | bool | `true`: lets a value (or map key) through that the botocore model's list for that field lacks, because the service added it later |
| `complete` | bool | `true`: the stub does not load while its answer leaves out a member the botocore model calls required; the message lists them |
| `partial` | bool | With ini `mockkit_complete_answers`: `true` says this answer is short on purpose |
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
> been (`.waited`).

> [!NOTE]
> Clients of aiobotocore and aioboto3 use the same stubs. An S3 `Body` or a Lambda `Payload` is aiobotocore's own body
> (`await body.read()`, `async with`, `async for`), and stubbed errors go through its retry decision too.

### Pages

`"strict_pages": true` on every page of a listing ties each page to the token the page before it returned:

```json
{"aws": [
  {"service": "dynamodb", "operation": "Query", "plain": true, "strict_pages": true,
   "response": {"Items": [{"pk": "o-1"}], "LastEvaluatedKey": {"pk": "o-1"}}},
  {"service": "dynamodb", "operation": "Query", "plain": true, "strict_pages": true,
   "response": {"Items": [{"pk": "o-2"}]}}
]}
```

| The code | Gets |
|---|---|
| sends the token page 1 returned (here as `ExclusiveStartKey`) | page 2 |
| calls again without it | no page: the test fails and the message shows the token that was dropped |
| sends another token | no page |
| starts again after the last page, or asks for a page twice with the same token | the page |

The names of the tokens come from botocore's paginators, so it works for every operation that has one, also with
several tokens (Route 53); without a paginator, `NextToken` counts (Textract `GetDocumentAnalysis`). A page whose
answer holds no token ends the listing; the next `strict_pages` stub starts a new one. While a listing is open, a second
one that the same `match` fits counts as a dropped token: give the two a `match` that tells them apart.

### Lambda `Invoke`

| The call | Answer |
|---|---|
| `InvocationType` `RequestResponse` (the default) | the stub's `Payload`; the return value of a function given with `kit.answer` |
| `Event` | 202 and an empty payload; a function given with `kit.answer` runs |
| `DryRun` | 204 and an empty payload; the function does not run |
| a function given with `kit.answer` raises | 200, `FunctionError: "Unhandled"`, and `errorMessage`, `errorType`, `requestId`, `stackTrace` as payload |

A stub whose `match` says `Event` or `DryRun` and whose response has a `Payload` does not load: AWS never sends one.

### The status of an error

The SDK retries by code and status, so an `error` with no `status` gets the one AWS gives it. The first row that fits
decides:

| The code | Status |
|---|---|
| is a number (`"404"`, what boto3 shows for an S3 `HeadObject` answer) | that number |
| is an exception of the service with a status in the botocore model | the model's |
| is an exception the model marks as the service's own fault (`KMSInternalException`) | 500 |
| is in a table from the AWS documentation: S3, EC2, services that speak AWS JSON, common errors | the table's: S3 `InternalError` 500, `SlowDown` 503, `PreconditionFailed` 412; `AccessDeniedException` 400 for AWS JSON, else 403 |
| is anything else | 400 |

A code the botocore model does not have (S3 `InternalError`) needs `"unmodeled": true`. The tables, with the page of
each, are in [`error-status.json`](../src/mockkit/data/error-status.json).

`code` may be the exception's name or the code AWS sends; the caller sees what AWS sends. For SQS `QueueDoesNotExist` that
is `AWS.SimpleQueueService.NonExistentQueue`, and `client.exceptions.QueueDoesNotExist` still catches it.

A code that belongs to the service but that the called operation does not declare (`ConditionalCheckFailedException` for
`GetItem`) still loads. `mockkit check FILE` and the end of the pytest run list it under "mockkit notes"; no warning is
raised, so `filterwarnings = error` is not affected. `"unmodeled": true` in the error silences the note.

## HTTP stubs (`"http": [...]`)

| Key | Type | Meaning |
|---|---|---|
| `method` | string | `GET` (default), `POST`, … |
| `path` | string | `/users/{id}`: one path segment per placeholder |
| `match` | object | `query`, `headers` (case-insensitive), `json` (subset), `json_exact`, `body_contains`, `ndjson` (a body of JSON lines, matched line by line; `_bulk`, `_msearch`), `sigv4_service` (`es`, `aoss`, …; also presigned URLs), `sigv4_region` |
| `status` | int | Default 200 |
| `json` / `text` / `body_b64` / `body_file` | any | The body; one of them. `body_file` is a file, named from the mock file, whose bytes are sent; give its `Content-Type` in `headers` |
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
endpoint with the other role. A write that nothing commits is noted at the end of
the run ([transactions](mysql.md#transactions-a-missing-commit)).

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
| `{"$file": "a.pdf"}` | AWS bytes (S3 `Body`, Textract `Bytes`) equal to the file's; `{"$b64": "..."}` for bytes written here |
| `true` | `true` only; `1` does not match |
| `lambda v: v > 0` | in a test only, not in a file: the function returns `True` for the value ([a function as a check](#a-function-as-a-check)) |

A `$` key that is nearly one of these is refused, with the right one: `` `$regx`: did you mean `$regex`? `` Other `$`
keys, such as `$ref`, are data.

Requests are compared in JSON form: bytes as JSON or base64, datetimes as ISO strings. A call with no matching stub
fails with the first difference for each candidate stub.

### A function as a check

For a rule that no operator says. It works in the `match` of `mockkit.stub`, `answer` and `verify`, as the value of a key:

```python
def is_paid(order):
    assert order["status"] == "paid", "only paid orders are shipped"
    return True


mockkit.stub("POST /v1/refunds", {"json": {"cents": lambda c: 0 < c <= 5000}}, {"status": "paid"})
mockkit.stub("sqs.SendMessage", {"MessageBody": {"$json": is_paid}}, {"MessageId": "m-1"})
```

| The function | Means |
|---|---|
| gets | a copy of the value; with `plain`, a plain DynamoDB value (numbers are `Decimal`, sets are sets) |
| returns `True` or `False` | it fits, or not |
| fails an `assert` | it does not fit, and the message says why |
| returns something else, or raises another error | the function is wrong: the test fails, also with `times=0` |

For HTTP it works in `json`, `ndjson`, `query` and `headers`. It may be called more than once for a request, so let it only look.

## pytest

| Item | Meaning |
|---|---|
| `@pytest.mark.mockkit` with no file | The test's own file is used when it exists: `mocks/<test file>/<test>.json` next to the test file (`<Class>__<test>.json` for a method). A JSON file in that folder that no test uses is an error ([start and end](auto.md)) |
| ini `mockkit_auto` | `true`: the mocks are on for every test, marker or not. A test with no file has no stubs |
| `@pytest.mark.no_mockkit` | With `mockkit_auto`: leave this test, class or module without the mocks |
| ini `mockkit_mocks_dir` | The folder name used above (default `mocks`) |
| ini `mockkit_aws` / marker `aws=False` | `false`: AWS stubs off, AWS calls left to another tool such as a service simulator ([stories with a simulator](writing-stories.md#stories-with-a-service-simulator)) |
| ini `mockkit_leave` / marker `leave=["textract"]` (also `Kit`) | These services are left to another tool, and stubs answer all others ([leave one service](simulators.md#leave-one-service-to-another-tool)). The marker wins |
| ini `mockkit_sleep` / marker `sleep=` (also `Kit`) | `real` (default) or `skip`: the code does not wait ([nobody waits](#nobody-waits)). The marker wins |
| ini `mockkit_fake_aws` | `true` (default): a Region and fake keys where there are none ([Region and keys](#region-and-keys)) |
| ini `mockkit_weak` / marker `weak=` | `fail` (default), `note`, `off`: a test that checks nothing, and a request that no test of the run looks at ([which mock, when](which-mock.md#tests-that-would-not-notice)). Unless `off`, a request [sent twice](which-mock.md#a-request-sent-twice) is noted |
| `@pytest.mark.mockkit("a.json", "b.json", strict=True)` | Files relative to the test file. Closest marker first: a test's own file wins over a module's. `strict=False` skips the teardown checks; `moto=["dynamodb"]` lets [moto](flows.md#moto) answer calls no stub matches, `simulators=["dynamodb"]` a [service simulator](simulators.md) |
| `values={"status": "paid"}` on the marker (also `Kit`, `kit.load`) | The arguments of a [Jsonnet](jsonnet.md) mock file that is a function |
| `hosts=["https://pay.example.com"]` on the marker (also `Kit`) | Addresses written into the code lead to mockkit's server, `mysql://...` to its MySQL server ([guide](legacy.md#addresses-written-into-the-code)) |
| ini `mockkit_simulators` | Services a [simulator](simulators.md) answers in every test, when no stub matches: `dynamodb`, `sqs`, `sns`, `s3`. A marker's `simulators=[...]` wins |
| `mockkit` fixture | The active `Kit`: `.url`, `.calls`, `.stub(...)`, `.replace(...)`, `.verify(...)`, `.in_order(...)`, `.answer(...)`, `.load(file)`, `.memory.values`; with moto `.table(...)`, `.queue(...)`, `.bucket(...)`, `.topic(...)`, `.stream(...)`, and between them `.subscription(...)`, `.rule(...)`, `.notification(...)` ([routing](flows.md#routing-subscriptions-rules-and-notifications)) |
| ini `mockkit_complete_answers` | `true`: every AWS stub must hold the members the botocore model calls required (default `false`: a stub needs only the fields your code reads). `"partial": true` lets one stub out |
| ini `mockkit_limits` | `true` (default): a request over a documented AWS limit gets AWS's error. `warn`: only a warning. `false`: not checked. In `[tool.pytest]` of pytest 9 in quotes. A `limits` key in a mock file wins ([limits](limits.md)) |
| `--mockkit-weather=rough`, marker `weather=` | Messages come twice or out of order, reads are stale, batches done in part, calls throttled: what AWS documents it may do. `calm` (default), `rough`, or effects by name. The marker wins, then a `weather` key in a mock file ([weather](weather.md)) |
| `--mockkit-seed=7`, marker `seed=` | The same weather again. Without it a new seed each run, shown at the top and with a failed test |
| ini `mockkit_settle` | Seconds the end check waits for late calls while a stub is unused (default `1.0`; `0` does not wait) |
| `env={"PAY_URL": "{url}"}` on the marker | Environment variables for the test; `{url}` is replaced with the HTTP server's address. The closest marker wins; the old values come back after the test |
| `tls=True` on the marker (`HttpMock(tls=True)`) | The HTTP server speaks HTTPS with a certificate for `127.0.0.1` and `localhost`, signed by a throwaway CA. `{ca}` in `env=` (or `mockkit.http.ca_cert`) is the CA's PEM file; give it to the client so it checks the certificate ([OpenSearch guide](opensearch.md#https-and-tls)) |
| `require_sigv4=`, `sigv4_credentials=`, `opensearch=` on the marker (also `Kit`, `HttpMock`) | The mock file's keys of the same name; the marker wins over a file |
| `deny=`, `policy=` on the marker (also `Kit`) | Calls the code may not do, as in a mock file; both count together with those of the files ([permissions](permissions.md)) |
| ini `mockkit_offline` | `true`: fake AWS keys and a fake account id, no AWS profile or other credential source, and any AWS call to a host that is not local is refused, from before the root `conftest.py` is imported. Off with `--mockkit-record` |
| `--mockkit-fill` | At the end of each test, write a stub to start from for every call no stub answered into the test's first mock file (created if missing). Stubs already there are never changed; see [setup](setup.md) |
| `--mockkit-record` | Send AWS calls to real AWS and write them into the test's file; refused when `CI` is set unless `MOCKKIT_ALLOW_RECORD=1` |
| `--mockkit-strict-age[=DAYS]` | A recording made with a botocore far from the installed one fails its test (without the option it is a note at the end of the run); with `=DAYS`, also one older than that ([recording](recording.md#old-recordings)) |

## Python API

| Object | Use |
|---|---|
| `AwsMock(entries, record=False, limits=None)` | Context manager with inline AWS stubs; mocks nest, the innermost answers first |
| `HttpMock(entries)` | Local HTTP server (`.start()`, `.url`, `.stop()`, `.calls`, `.unmatched`) |
| `Kit(*files, base=".", record=False, strict=True, settle=1.0, limits=None, complete_answers=False, strict_age=False, deny=None, policy=None, weather=None, seed=None, values=None, hosts=(), leave=(), sleep="real")` | Both, from files; `verify()` with no arguments runs the teardown checks |
| `kit.calls` | Every AWS and HTTP call of the test, as `Call` objects (`.seq`, `.kind`, `.target`, `.stub`, `.request`, `.thread`), in order. An SDK's own retries are calls too: `.attempt` is 1, 2, 3, …, and `.waited` the seconds the SDK would have slept so far. "Gave up after 3 attempts, about 3 seconds": `kit.calls[-1].attempt == 3 and kit.calls[-1].waited <= 3` |
| `kit.clock` | The clock of the test: `.now()`, `.advance(minutes=15)`, `.set(datetime)`, `with .frozen(using=None):` for the code under test ([time](flows.md#time)) |
| `kit.weather` | `.applied`: what the [weather](weather.md) did to this test; `.seed`; `.report()` as in a failed test |
| `kit.verify(target, *, stub=None, times=None, at_least=None, at_most=None, match=None, plain=False, timeout=None, after=None)` | How often a call happened; no count = exactly once; returns the calls ([Mockito](mockito.md#verify-how-often)) |
| `kit.in_order(*steps)` | Targets or `Call`s happened in this order; a target called more than once must be narrowed down |
| `kit.stub(target, match=None, response=None, *, error=None, status=None, headers=None, times=None, lenient=False, name=None, plain=True)` | [A stub in one line](#a-stub-in-one-line) |
| `kit.replace(target, *, returns=None, raises=None, runs=None, times=None, lenient=False)` | [A Python function in the way](#a-python-function-in-the-way); returns an object with `.original` and `.calls` |
| `kit.waits` | With `sleep="skip"`: the seconds the code would have slept, `[1, 2, 4]` ([nobody waits](#nobody-waits)) |
| `kit.answer(target, fn, *, plain=False, match=None, times=None, lenient=False, name=None)` | Answer an AWS call with `fn(request)` ([Mockito](mockito.md#answer-one-function-instead-of-many-stubs)) |
| `kit.deny(action, resource="*", *, lenient=False)` | From now on such a call gets the service's access-denied error ([permissions](permissions.md#deny)) |
| `kit.as_role(policy=None, name="role")` | `with` block: calls the test makes itself are under `deny` and `policy` too ([whose calls are checked](permissions.md#whose-calls-are-checked)), or under a role of its own |
| `kit.unused_permissions()` | What the policies allow and no call of the test needed ([permissions](permissions.md#permissions-nobody-needs)) |
| `kit.together(10, fn)`, `kit.together(a, b, *, timeout=30)` | Run callers at the same moment, in threads; returns their values in order ([races](races.md)) |
| `kit.meet(target, count=2, *, match=None, plain=False, timeout=5)` | The next `count` calls wait for each other, each with its answer ready ([races](races.md#hold-them-at-one-point)) |
| `kit.items(table)`, `kit.objects(bucket)`, `kit.messages(queue)` | What moto holds now, as plain JSON; no call of the test: not counted, no permission, no weather |
| `kit.expect_no_stub(target=None, *, any_thread=False)` | `with` block for a test that calls AWS without a stub on purpose; any other such call fails the test at the end. Counts the calls of the thread that entered the block; `target` (`"sqs.SendMessage"`) names the operation; the block fails when there was no such call |
| `kit.mysql` | The MySQL server: `.committed`, `.rolled_back`, `.failover()`, `.drop_connections()`, `.down()`, `.reader` ([MySQL](mysql.md)) |
| `kit.invoke(handler, event, *, function_name=None, timeout=3.0, policy=None)` | Call a Lambda handler as AWS does; an HTTP request gives a checked `Response` ([requests](event-sources.md#a-request-and-its-answer)) |
| `mockkit.sources` | Events for a handler: `rest_api`, `http_api`, `function_url`, `alb`, `dynamodb_stream`, `kinesis`, `s3`, `s3_test_event`, `scheduled_rule`, `scheduler` ([table](event-sources.md)) |
| `MockError` | Raised for every stub problem (subclass of `AssertionError`) |

### A stub in one line

For a test that needs no file. It is checked like a stub in a mock file, and `times`, `lenient` and `name` mean the same:

```python
mockkit.stub("dynamodb.GetItem", {"Key": {"pk": "SKU#kettle"}}, {"Item": {"qty": 12}})
mockkit.stub("dynamodb.PutItem", error="ConditionalCheckFailedException")
mockkit.stub("POST /v1/refunds", {"json": {"amount": 3000}}, {"id": "r-1"}, status=201)
mockkit.stub("GET /label.pdf", response={"$file": "label.pdf"}, headers={"Content-Type": "application/pdf"})
mockkit.stub("GET /v1/rates", error="connection_reset")
```

| Part | Meaning |
|---|---|
| target | `"service.Operation"` or `"METHOD /path"`, as in `verify` |
| `match` | As in a mock file. `None` takes any request and `{}` says so on purpose ([why it matters](which-mock.md#a-request-that-no-test-looks-at)) |
| `response` | AWS: the parsed response. HTTP: JSON; text, bytes or `{"$file": ...}` are sent as they are. A path counts from the test file |
| `error` | AWS: an error code, or the whole `error` object. HTTP: a `fault` |
| `plain` | DynamoDB values are plain (`{"qty": 12}`). `plain=False` takes the typed form (`{"qty": {"N": "12"}}`), which is refused otherwise |

Messages name the line of the test: `unused stub test_stock.py:12: stub dynamodb.GetItem`.

**It comes first.** For the same call it answers before a stub of a mock file and before an `answer`, so a test can change
one answer of a shared file. The replaced stub of the file does not count as unused, unless it has `times`: then it is a
step of a sequence, such as one throttle before the answer, and the test would no longer show it.

### A Python function in the way

```python
mockkit.replace("mailer.send", returns="ok")
mockkit.replace("payment.charge", raises=Declined("no money"))
mockkit.replace("uuid.uuid4", runs=lambda: "id-1")

mockkit.verify("mailer.send", match={"to": "ann@mail.example"})
mockkit.in_order("dynamodb.PutItem", "mailer.send")
```

The function gives way until the test ends. Compared with pytest's `monkeypatch.setattr`:

| | `monkeypatch` | `mockkit.replace` |
|---|---|---|
| The code calls it with wrong or missing arguments | passes | `TypeError`, as from the real function |
| Nobody calls it | passes | the test fails, unless `lenient=True` |
| Another file did `from payment import charge` | the real one runs | replaced there too, in the files of your project |
| How often, in what order | you write it | `verify` and `in_order`, together with AWS and HTTP; `match` compares the arguments by name |

`times=1` answers one call, then the real function is back. `.original` is the real one: a function that dies right after its
work is `runs=` with a call of `original` and a `raise`. Methods go by their class: `"shop.Cart.total"`. For values that are
no functions, `sys.argv` for example, use `monkeypatch`.

Replace as little as you can: [which mock, when](which-mock.md).

### Nobody waits

```python
@pytest.mark.mockkit(sleep="skip")
def test_it_waits_longer_each_time(mockkit):
    assert importer.run() == "gave up"
    assert mockkit.waits == [1, 2, 4]
```

`time.sleep` and `asyncio.sleep` return at once, also after `from time import sleep`. The clock of the test moves on by the
same time, so delayed messages come and `clock.frozen()` shows it. This holds for your code, your tests, and libraries that
try again for it (`tenacity`, `backoff`, `retrying`, `stamina`, `polling`, `urllib3`); other libraries really wait. The SDK's own retries
never sleep with a mock on: see `.waited` of a call. For every test: ini `mockkit_sleep = skip`.

### Region and keys

| Missing | A test gets |
|---|---|
| A Region: no variable, no profile, no argument | `us-east-1`, for the whole run, so also for a client that is made when a file is loaded |
| AWS keys in the environment | Fake ones (`testing`). They win over a profile in `~/.aws` |

Real keys that your shell has (`AKIA...`, `ASIA...`) are taken away while a test runs. What a `conftest.py`, a fixture or `env=`
sets stays. Not with `aws=False`, `leave=` or `--mockkit-record`: there another tool, or AWS, needs the keys. Off: ini
`mockkit_fake_aws = false`.

## Long jobs: `mockkit.jobs`

Each function returns stubs for `kit.load_doc({"aws": [...]})` (the `mockkit` fixture is a `Kit`), or for a mock file. The
test says which statuses the job goes through; the last one repeats.

| Function | Answers |
|---|---|
| `execution(("RUNNING", "SUCCEEDED"), output=...)` | Step Functions `StartExecution`, then `DescribeExecution`. `output` comes with `SUCCEEDED` only (`null` when you give none), `error=` and `cause=` with `FAILED`. Statuses that end with `ABORTED` also answer `StopExecution`. `input=` is what the start must send, compared as JSON |
| `sync_execution("SUCCEEDED", output=...)` | `StartSyncExecution` of an Express state machine. A failed execution is [also a 200 answer](https://docs.aws.amazon.com/step-functions/latest/apireference/API_StartSyncExecution.html), with `status`, `error` and `cause` |
| `textract_job(kind, ("IN_PROGRESS", "SUCCEEDED"), blocks=[...])` | Textract `Start...` and `Get...`. `kind` is `"analysis"`, `"detection"`, `"expense"` or `"lending"`; `blocks` is the list the job returns, `match=` what the start must ask for |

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
| `mockkit check FILE [--spec SPEC]` | AWS stubs against botocore models, with a note for an error code the operation does not declare; HTTP stubs against the contract |
| `mockkit openapi SPEC -o FILE [--seed N]` | One HTTP stub per operation: the spec's example, else seeded values |
| `mockkit fake SCHEMA [--pointer P] --count N --cache FILE [--hint H] [--model M] [--refresh]` | Records from OpenAI, cached ([fake data](fake-data.md)) |
| `mockkit doctor [PATH]` | The recordings under PATH by age, and which to record again |
| `mockkit render FILE [--value NAME=VALUE]` | Print the JSON a [Jsonnet](jsonnet.md) file becomes; `check` takes `--value` too |
| `mockkit scan PATH... [--all]` | Where to test code that has no tests, and what to mock there; reads the source, never runs it ([guide](legacy.md)) |
| `mockkit fmt PATH... [--check]` | Write mock files and `*.cases.json` on fewer lines: what fits on a line of 118 stays on it. The content, the key order and the way numbers are written stay. Other JSON and Jsonnet are not touched. `--check` writes nothing and exits with 1 when a file would change |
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
