# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed (behaviour that can fail a test that passed before)
- A call with no stub now fails the test at the end even when the code under test caught the error. A test that
  makes such a call on purpose wraps it in `with kit.expect_no_stub():`.
- An error stub with no `status` takes the status of the modeled exception (404 for `NoSuchKey`), and
  `InternalFailure` / `InternalServerError` get 500 and `ServiceUnavailable` 503, so SDK retries behave as on AWS.
- Lambda `Invoke` with `InvocationType=Event` answers 202 and `DryRun` 204, both with an empty payload, whatever the
  stub says (checked on AWS). A local `answer` for `lambda.Invoke` that raises gives `FunctionError: "Unhandled"` and
  the error JSON, as a failing function does. A `Payload` is matched after parsing (bytes, text or file, any key order).
- A `_bulk` stub that answers a different number of items than the request has actions fails the test.
- A string in a stub's answer must be one of the values the botocore model lists for that field (`"JobStatus": "succeeded"` fails at load and names the allowed ones); `"open_enums": true` in a stub lets a value through that the model lacks. Required output members are not checked.
- `rds.iam_user()` reads the IAM token: user, lifetime (15 minutes) and shape; `host=` and `port=` also check the endpoint.

### Added
- Docs: [a Python test with a JSON mock file](docs/python-tests.md), one worked example (`examples/pyjson`) with the
  failure messages it quotes checked by a test.
- Tests written in JSON: a `*.cases.json` file names a function (`"call": "module:function"`) or a Lambda handler
  (`"lambda": "module:handler"`) and lists cases, each with an `input` (or `input_file`, `event`), an expected `output`
  (or `output_file`, or `raises`) and a `mocks` file. pytest collects every case as a test; the output is compared
  exactly (`partial` relaxes it) with the mock-file operators (`$regex`, `$json`, `$unordered`, `$exists`); the mock file's
  `expect`, unused stubs and unmatched calls fail the case; a mistake in the file is a collection error. Guide:
  [Tests written in JSON](docs/cases.md); `mockkit schema --cases` for editors.
- A stub can belong to one Region: `"region": "us-east-1"`. A client in another Region gets no answer from it and the
  failure says so; on AWS the same queue or table does not exist for that Region (conformance cases
  `sqs.region.other-region-client`, `dynamodb.region.other-region-client`). Stubs without `region` answer every Region.
- SigV4 is verified, not only read: `HttpMock(sigv4_credentials=(key, secret))` / `Kit(sigv4_credentials=...)` make a stub
  with `sigv4_service` match only a request whose Authorization header carries the signature those credentials make
  (canonical request recomputed; access key, 15-minute age and body hash checked too; the failure says which). Without
  credentials only the scope (service, Region) is checked, as before. `require_sigv4="es"` refuses every request that
  is unsigned or signed for another service or badly (403) and fails the test. Presigned URLs are not verified.
- `story.on(..., retries=2)` for SNS, EventBridge and S3 consumers: a failing function is called up to three times in
  all, as AWS does for an asynchronous invocation (the wait between tries is not simulated).
- `mockkit.jobs`: `execution(("RUNNING", "SUCCEEDED"), output=...)` for Step Functions and `textract_job("analysis",
  ("IN_PROGRESS", "SUCCEEDED"), blocks=...)` for Textract: stubs that answer the job's statuses in order, with
  Textract's pages of 1,000 blocks and a `NextToken`. No state machine and no OCR.
- A poller for SQS consumers in flows: `story.on("orders", text, handler, batch_size=10, report_batch_item_failures=True,
  max_receive_count=3, dead_letter="orders-dlq", timeout=30, function_name=...)` gives the handler up to `batch_size`
  messages in one event, sends the whole batch back when the handler raises or runs past `timeout` on the fake clock,
  returns only the `batchItemFailures` it lists (an invalid answer returns all), moves a message to the dead-letter queue
  after `max_receive_count` receives (`story.dead_letters(name)`), fails the test with the receive history when there is
  no dead-letter queue, and passes a context object and the `AWS_LAMBDA_FUNCTION_NAME` / `AWS_REGION` variables. Without
  these options a consumer behaves as before (one record per call). FIFO group blocking and asynchronous retries are not done.
- `kit.clock`: one clock for a test. It starts at the Unix epoch (event fields stay as they were) and moves only with
  `advance(seconds=..., minutes=..., hours=..., days=...)` or `set(datetime)`. SQS `SentTimestamp`, SNS `Timestamp`,
  EventBridge `time`, S3 `eventTime` and the S3 `sequencer` (rising for every event) read it; a message sent with
  `DelaySeconds` is delivered to a flow consumer only when the clock reaches it; `ApproximateFirstReceiveTimestamp`
  is the delivery time.
- A limits layer: requests over documented AWS limits (DynamoDB batch of 26 writes, SQS message over 1 MiB, SQS or SNS
  batch of 11, SNS message over 256 KiB, EventBridge 11 entries, ...) get the error AWS answers, before any stub or
  moto answers. The rows, with their source page and the conformance snapshot that shows AWS doing it, are in
  `src/mockkit/data/limits.json`. Off with `Kit(limits=False)` / `AwsMock(limits=False)`. This is on from the first
  release (no warning release): a test that sent an over-limit request would have failed on AWS.
- `conformance/`: one case body that runs against real AWS (`python -m conformance.record`) and against mockkit with
  moto (`pytest conformance`); 19 rules recorded on AWS, differences listed in `conformance/known-differences.json`,
  parity table in [docs/conformance.md](docs/conformance.md).
- Recordings carry a `recorded` header (botocore and mockkit versions, date, Regions); a recording made in one
  account replays in another (account ids in ARNs are compared as scrubbed). `mockkit doctor [PATH]` lists
  recordings by age.

### Fixed (docs)
- opensearch-py retries 502, 503 and 504 by default, not 429. Packets over 16 MB work (tested).

## [0.10.0] - 2026-12-18

### Added
- MySQL: a server for the real wire protocol (`mysql` stubs and `mysql_server` in a mock file, `MysqlMock` in
  Python). Text and binary (prepared) results, OK packets and errors with MySQL's numbers, TLS and
  `require_tls`, `mysql_native_password` / `caching_sha2_password` / `mysql_clear_password` (RDS IAM tokens),
  faults and delays. `{mysql_host}`, `{mysql_port}`, `{mysql_url}` in `env=`. Guide: [MySQL](docs/mysql.md).
- AWS MySQL: `mockkit.rds` builds RDS and Aurora answers (instances, clusters, snapshots, errors, waiters), Data API
  answers (`ExecuteStatement`, batch, transactions, JSON records), Secrets Manager secrets and IAM-auth users.
  `data_api: true` on a `mysql` stub makes `rds-data` answer the same statement; `{mysql_host}` / `{mysql_port}` in an
  AWS stub's response show the mock server as the endpoint; `flavor: aurora` answers `@@aurora_server_id`,
  `@@innodb_read_only` and `AURORA_VERSION()`.
- Eleven Given / When / Then stories for OpenSearch and AWS MySQL (`examples/stories`), with their stub files.
  `Kit.tls`; a `mysql_server` can be loaded by a Given while nothing has connected.
- One CA for a `tls=True` test: HTTP and MySQL servers share it (`kit.ca_cert`, `{ca}`).

## [0.9.0] - 2026-12-18

### Added
- OpenSearch: `match.ndjson` (a body of JSON lines, matched line by line: `_bulk`, `_msearch`) and
  `match.sigv4_region`. `mockkit.opensearch` builds answers shaped like a cluster's: search, scroll, point in time,
  bulk, documents, SQL, PPL, errors, plus stub helpers. Guide: [OpenSearch](docs/opensearch.md).

- HTTPS: `HttpMock(tls=True)` / `@pytest.mark.mockkit(tls=True)` serve TLS with a certificate from a throwaway CA
  (`ca_cert`, `{ca}` in `env=`); the client keeps certificate checking on. New dependency: `trustme`.

### Changed
- The "no stub matched" reason for a SigV4 mismatch names the key (`sigv4_service` or `sigv4_region`).

## [0.8.0] - 2026-12-16

### Added
- `mockkit_aws = false` (ini) and `@pytest.mark.mockkit(aws=False)`: AWS stubs off, so a story can run next to a
  service simulator, moto or LocalStack that answers the AWS calls. An AWS stub, `moto=` or record mode is refused
  in that mode with a reason ([guide](docs/writing-stories.md#stories-with-a-service-simulator)).

### Fixed
- The stories document says its scenarios are answered from stub files only when a scenario used stub files.

## [0.7.0] - 2026-12-05

The common AWS services, checked, and less to write at the start and end of a test. A test now walks every
operation of every boto3 service through mockkit: 19,354 of 19,385 pass ([which services work](docs/services.md)).
On four sample apps, the 14 lines of test code that only started or ended a test are gone; the mock file holds
that data instead ([guide](docs/auto.md)).

### Added
- Event streams: Bedrock `ConverseStream` and `InvokeModelWithResponseStream`, S3 Select, Lambda response
  streams. Write the stream as a list of events. An event that is an error is raised when the code reaches it.
- The mock file is found by the test's name when the marker names none: `mocks/<test file>/<test>.json`. A JSON
  file there that no test uses is an error, so a misspelled name cannot go unnoticed.
- ini `mockkit_auto = true`: the mocks are on for every test, marker or not. `@pytest.mark.no_mockkit` leaves one
  test, class or module out.
- Mock file sections `env`, `resources` (moto tables, queues, topics and buckets, with their first content) and
  `expect` (what queues, tables and buckets hold at the end, and how often calls happened).
- `docs/services.md`, written by the test that walks all services, and 46 tests of what people use on 37 common
  services (paginators, waiters, S3 transfers, presigned URLs, `boto3.resource`, retries, async clients).

### Changed
- An answer is checked for its field names and types only. It no longer needs every field the service model
  calls required, and it may hold values the model allows only in a request (Kinesis `FailedRecordCount: 0`).
- A waiter does not sleep between tries while a mock is on (a DynamoDB `table_exists` waiter took 20 s per try).
- `--mockkit-fill` on a test with no file in the marker writes the test's own file. Before, it said that it
  needed a file.
- `ResponseMetadata.RetryAttempts` counts the tries before the answer, as botocore reports it.
- DynamoDB `BatchWriteItem` and `BatchGetItem` answers get the empty `UnprocessedItems` / `UnprocessedKeys` that
  AWS always sends, so `Table.batch_writer()` works with a short stub.
- `mockkit_offline` sets a fake `AWS_ACCOUNT_ID`.

### Fixed
- In `def test(app, mockkit)`, the `app` fixture ran before the mocks were on, so an AWS call in it was not
  mocked. The mocks now start before any function-scoped fixture of the test, also when the test takes the
  `mockkit` fixture without a marker. Such a fixture therefore ends before the end-of-test wait: one that must
  outlive the mocks (to stop a timer thread) needs module scope.

## [0.6.0] - 2026-12-04

Easier test setup. We set up three small apps from an empty folder to a passing test. With 0.5 that took 221 lines
written or pasted by hand; with 0.6 it took 70 ([guide](docs/setup.md)).

### Added
- `--mockkit-fill`: at the end of each test, mockkit writes a stub for every call that had none into the test's mock
  file, and creates the file if needed. You fill in the answers. Stubs already in the file are never changed, a
  stub that still holds `$todo` never lets a test pass, and parallel workers that share a file take turns.
- ini `mockkit_offline = true`: fake AWS keys, no AWS profile, and any real AWS call is refused. It replaces the
  conftest every project copied, and it starts before the root `conftest.py` is imported.
- `env={...}` on the marker: environment variables for the test; `{url}` is replaced with mockkit's HTTP server.
- A hint when HTTP stubs were never used and the code never used mockkit's server address.

### Changed
- Suggested stubs: timestamps become a pattern, so the next run still matches, and JSON text becomes `{"$json": ...}`.
  The `$todo` lists the answer's field names.
- A failed test shows the stub to paste for an HTTP call nothing answered. Before, it was shown only when the test
  otherwise passed.

## [0.5.0] - 2026-12-04

Checks borrowed from Mockito. We planted 10 bugs in a refund service and made 3 harmless changes. A careful 0.4 test
caught all 10 bugs, but it also failed on all 3 harmless changes. A test written with `verify` and `in_order` catches
all 10 bugs and stays green on the harmless changes ([guide](docs/mockito.md)).

### Added
- `mockkit.verify(target, times=..., match=..., timeout=..., after=...)`: how often a call happened. No count means
  exactly once, as in Mockito. `timeout` waits for calls from other threads; `after` waits the whole time.
- `mockkit.in_order(...)`: the order of calls, across AWS and HTTP.
- `mockkit.calls`: every AWS and HTTP call of the test, numbered in the order they happened.
- `{"$unordered": [...]}`: a list with the same items in any order.
- `"lenient": true` (the stub may stay unused) and `"name"` on stubs.
- `mockkit.answer("dynamodb.GetItem", fn)`: one function answers many calls.
- A note under a failed test names the real cause: which HTTP stub did not answer, and why.
- ini `mockkit_settle`: the end check waits up to 1 second for late calls while a stub is unused.

### Changed
- With `"plain": true`, a `$regex` also matches a DynamoDB number (`{"N": "10"}`), not only text.

### Fixed
- An AWS call with no stub in another thread let the test pass (pytest only warned). Now the test fails.
- The Story section was hidden by `--show-capture=no`.
- `$regex` and other operators inside a `plain` DynamoDB map never matched.
- A failing test could have its own error replaced by an HTTP stub server error.
- A mock file that failed to load could leave some of its stubs behind.
- A bad `$regex`, or `$exists` with a value that is not true or false, failed only when a call came in.

## [0.4.0] - 2026-12-04

Whole-flow tests and easier writing. Measured on 15 planted hand-off bugs: the best 0.3.0 test caught 13, a flow test
with `at_once` catches 15. When a step and its own stub change but the next step's stub does not: 2 of 7 before, 7 of 7
now. Three harmless code changes stay green.

### Added
- `story.on(source, text, handler)`: the messages a step sends (SQS, SNS, EventBridge, S3) run the next step, shown as
  its own step with the one before it ([guide](docs/flows.md)).
- `story.delivery`: `after`, `at_once`, `twice`, `manual`; `story.deliver(source)`.
- Stub memory: `remember`, named groups in `$regex`, `${name}`, `$from`; `$json` matches text that holds JSON.
- `moto=[...]` on the marker: moto answers calls no stub matches for the services you name (`mockkit[moto]`);
  `mockkit.table`, `.queue`, `.bucket`, `.topic`.
- `story.given(..., run=...)` sets things up with code.
- A call without a stub prints one to paste; a stub that still holds `$todo` does not load.
- `mockkit schema`: JSON Schema of mock files for editors.

### Fixed
- An error inside the HTTP stub server (a `MockError`) could be lost, so a test could pass.
- A `response_file` that holds a list is returned as a list (it became `{}`).
- `delay` also applies to a stub with a `fault`.
- Calls are listed in `.aws.calls` while recording.
- One HTTP stub list can be used by several mocks.
- An expected error read through `result.value` in a Then no longer marks the When as broken.

## [0.3.0] - 2026-12-03

Tests that read as documentation, designed over Gemini review rounds and measured: 8 how-to tests rewritten as
stories catch the same 9 planted bugs, and every failure names the business step.

### Added
- `story` fixture: `story.given / when / then` in plain pytest tests, plain `assert`s inside `then`
  ([guide](docs/writing-stories.md)).
- Stubs named by business fact: `stub="stock/kettles_12"` loads `mocks/stock/kettles_12.json`; `Fact` builds the
  sentence and the stub from the same values; `Kit.load_doc` loads a mock document built in Python.
- A **Story** section in pytest's failure output names the failed step; mismatched stubs, contract violations and
  unused stubs are tied to the step during which they happened.
- `pytest --mockkit-stories=PATH` writes a deterministic Markdown document (features, scenarios, examples tables,
  skip and xfail reasons, links to tests and stubs); works with pytest-xdist. Example: [docs/stories.md](docs/stories.md).
- `feature("...")` marker and the `mockkit_mocks_dir` ini setting.

## [0.2.0] - 2026-12-03

Learned from a head-to-head with moto, botocore Stubber, placebo, responses, respx, pook, pytest-httpserver, kmock,
proxy_mock and pytest-recording ([comparison](docs/comparison.md)). Each behaviour change has a test that fails on 0.1.0.

### Added
- Stubbed AWS errors go through botocore's own retry decision; results match real botocore over HTTP for 7 retry
  configurations × 2 error patterns. The backoff sleep is skipped.
- Async clients (aiobotocore, aioboto3) are answered from the same stubs.
- Requests answered by stubs under an `openapi` contract are checked against it (query parameters, JSON body).
- HTTP `fault`: `connection_reset` and `empty_response`.
- HTTP `match.json_exact` for exact request bodies.
- HTTP `template: true`: responses filled from `{{path.x}}`, `{{query.x}}`, `{{json.a.b}}`.
- Documentation site in `docs/`, generated cookbook and comparison pages, logo and charts.

### Changed
- The `mockkit` marker alone activates the mocks. Before, a test without the fixture argument made real calls.
- The HTTP server stops in about 20 ms instead of 0.5 s (the test suite went from 36 s to about 10 s).

## [0.1.0] - 2026-12-02

### Added
- JSON stubs for any boto3 service, checked against botocore models on load; partial matching, `times`, plain
  DynamoDB JSON, Lambda payloads, Textract responses built from documents.
- HTTP stubs served by a local server; OpenAPI stub generation and contract checks.
- Recording from real AWS with redaction; OpenAI fake data cached in files (experimental).
- pytest plugin with strict teardown checks; CLI `mockkit check | openapi | fake`.

[0.5.0]: https://github.com/phungmanhcuong/mockkit/compare/ad58e9e...main
[0.4.0]: https://github.com/phungmanhcuong/mockkit/compare/5b49a32...ad58e9e
[0.3.0]: https://github.com/phungmanhcuong/mockkit/compare/a72a2ee...5b49a32
[0.2.0]: https://github.com/phungmanhcuong/mockkit/compare/9fc66e4...a72a2ee
[0.1.0]: https://github.com/phungmanhcuong/mockkit/tree/9fc66e4
