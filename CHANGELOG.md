# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Less need for monkeypatch
- **Added**
  - `mockkit.replace("payment.charge", returns="ok")`: a Python function gives way for one test. Its arguments are checked, one
    that nobody calls fails the test, and `verify` and `in_order` know it
    ([reference](docs/reference.md#a-python-function-in-the-way)).
  - `sleep="skip"` on the marker and `Kit`, or `mockkit_sleep = skip`: the code does not wait, the clock of the test moves on,
    and `mockkit.waits` holds the seconds ([reference](docs/reference.md#nobody-waits)).
- **Changed**
  - A test needs no Region and no AWS keys of its own: `us-east-1` and fake keys where there are none. Real keys from the shell
    are taken away while a test runs. What a project sets stays; off with `mockkit_fake_aws = false`
    ([reference](docs/reference.md#region-and-keys)).

### Learned from Cucumber
- **Added**
  - Stories: `feature(rule="...")` groups them by business rule, `table=[{...}]` shows data under a step, and a Given that a
    fixture tells is the background of a feature ([guide](docs/writing-stories.md#rules-backgrounds-and-tables)).
  - A story of sentences only is planned: skipped, and 🚧 in the document ([guide](docs/writing-stories.md#planned-stories)).
- **Changed**
  - A step that does nothing fails the test: `story.then("...")` without `with`, a Then with an empty block, a When without
    an action. They passed, and the Then was missing in the document. **This can fail a test that passed before.**
  - The document writes "And" when a step has the same word as the one before.
  - An unknown argument of `feature(...)` is an error. It was ignored.

### Learned from Mockito
- **Added**
  - A function as a value of `match` in `mockkit.stub`, `answer` and `verify`: `{"cents": lambda c: c > 0}`. Before, it never
    matched ([reference](docs/reference.md#a-function-as-a-check)).
  - A failed test shows what the code sent and which stub answered. Secrets are hidden, and a recording is not shown.
  - A `POST` or a message that goes out twice, word for word, is noted at the end of the run
    ([guide](docs/which-mock.md#a-request-sent-twice)). No test fails because of it; `mockkit_weak = off` stops it.
- **Changed**
  - `mockkit.stub(...)` answers before the mock files and before an `answer`, as the last stubbing wins in Mockito. Before, a
    file's stub for the same call won, and the test's was ignored without a word. **This can change a test that has both.**

## [0.11.0] - 2026-12-29

### Good tests with simple mocks
- **Added**
  - `mockkit.stub("dynamodb.GetItem", {"Key": {"pk": "a"}}, {"Item": {"qty": 12}})`: a stub in one line of Python, for AWS and
    HTTP, with the checks of a mock file ([reference](docs/reference.md#a-stub-in-one-line)).
  - `leave=["textract"]` on the marker and `Kit`, or `mockkit_leave` in the ini file: one service is left to another tool, and
    stubs answer all others ([guide](docs/simulators.md#leave-one-service-to-another-tool)).
  - `mockkit fmt PATH`: mock files on fewer lines, same content. The examples of this repository went from 2,078 to 1,242
    lines. `--mockkit-fill` and `--mockkit-record` write new files this way; an existing file keeps its style.
  - `{"$file": "a.pdf"}` gives the bytes of a file, in an answer or a `match`; `body_file` does it for an HTTP body.
  - `jobs.textract_job(match=...)` and `jobs.execution(input=...)` say what the start of a job must ask for.
  - [Which mock, when](docs/which-mock.md): one page, with rules to copy for coding agents.
- **Fixed**
  - A plain DynamoDB value `{"$b64": ...}` is bytes. It was a map with the key `$b64`.
  - A `response_file` in the mock folder of its test was reported as a file no test uses.
  - The stories page showed a red cross for a `lenient` stub that was not used, and for a MySQL stub that the Data API used.
    It no longer holds the path of the project or of the home folder.

### Code without tests
- **Added**
  - `mockkit scan PATH` reads old code and says where to test it: which functions first, what to mock there, what stands in
    the way, which rules need no mock at all. [Guide](docs/legacy.md).
  - `hosts=["https://pay.example.com", "mysql://db.internal"]` on the marker and `Kit`: addresses written into the code lead
    to mockkit, with certificates checked.

### Mock files in Jsonnet
- **Added**
  - A `.jsonnet` file works wherever mockkit reads JSON that you write: mock files, `include`, `response_file`, cases
    (`*.cases.jsonnet`), IAM policies, OpenAPI documents. Extra `mockkit[jsonnet]`, [guide](docs/jsonnet.md).
  - `values={"status": "paid"}` on the marker, `Kit` and `kit.load` fills the arguments of such a file.
  - `mockkit render FILE` prints the JSON it becomes.

### From testing a real service (five functions in a chain)
- **Added**
  - `policy=` on `story.on`, `mockkit.invoke` and `mockkit.as_role`: each function of a chain has its own IAM role. With one
    policy for all, a function could use a permission that only another one has.
  - `mockkit.unused_permissions()` lists what a policy allows and no call needed.
  - A policy may be a Terraform template: `{"file": "role.json", "values": {"orders_arn": "..."}}`.
  - `mockkit.together(10, fn)` runs callers at the same moment, and `mockkit.meet("dynamodb.GetItem", 2)` holds their calls
    until all have their answer: [races](docs/races.md).
  - A `ClientError` that an `answer` function raises has the class that `except client.exceptions.X` catches.
  - `"include"` in a mock file: what many tests need lives in one file ([guide](docs/auto.md#include)).
  - `{"$json": {...}}` as the content of a bucket's object in `resources` and `expect`.
  - `mockkit.items(table)`, `mockkit.objects(bucket)`, `mockkit.messages(queue)`: what moto holds now, as plain JSON.
  - `simulators=["dynamodb", "sqs", "sns", "s3"]` on the marker, or `mockkit_simulators` in the ini file: simulators that replay
    recordings of AWS hold the state instead of moto (extra `mockkit[simulators]`, [guide](docs/simulators.md)). They are
    a fourth mode of the [comparison with AWS](docs/conformance.md).
  - [What is not tested](docs/not-tested.md): what rests on documentation, how to test it, what it would change.
- **Fixed**
  - Functions that ran at the same moment in threads left their role on for the test's own calls, and
    `AWS_LAMBDA_FUNCTION_NAME` and `AWS_REGION` set for the tests after it; one could lose these variables while it ran.
  - With moto, two threads could both win a conditional write to DynamoDB or S3. Now one does, as on AWS.
  - With moto, an answer no longer has an empty `Failed` list (SQS batches), or `ConsumedCapacity` and
    `ItemCollectionMetrics` that nobody asked for (DynamoDB): AWS leaves them out, so `answer["Failed"]` is a `KeyError`
    there. An item of 405,000 to 409,600 bytes is taken, as on AWS.
  - With moto, correct code was refused: one key in two tables of a `BatchWriteItem`, and `TransactGetItems` with more
    than 25 items. Two requests for one key with other attributes in a `BatchWriteItem` were taken; AWS refuses them.
  - A Lambda payload over the limit gives `RequestEntityTooLargeException` with AWS's text, no longer
    `RequestTooLargeException`; the error JSON of a function that raises has `requestId`. Both from recordings of AWS.
- **Changed**
  - The access-denied message of a function with a role of its own ends its ARN with the function's name, as on AWS.

### Changed (behaviour that can fail a test that passed before)
- A test that checks nothing fails, and a run of all tests ends with exit code 1 when none of them looks at a request a
  mock answered ([tests that would not notice](docs/which-mock.md#tests-that-would-not-notice)). `mockkit_weak = note` only says
  it, `off` switches it off. On the 1,034 tests of [mockkit-by-example](https://github.com/phungmanhcuong/mockkit-by-example) it
  found one gap, and a planted bug showed that it was real.
- A `$` key that is nearly an operator, such as `$regx`, is refused. It was compared, or answered, as it stood.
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
- **Flows**
  - Flows: a FIFO queue drops a message whose `MessageDeduplicationId` (or body, when no id is given) was sent in
    the last five minutes of `kit.clock`, as AWS does; `DelaySeconds` on a message to a FIFO queue fails the test.
    A test that sent the same message twice to a `.fifo` queue and wanted two deliveries gives each its own id, or
    advances the clock.
  - Flows with moto: a message a consumer handled is deleted from moto's queue, and the event's `receiptHandle` is
    moto's. The queue's `DelaySeconds` attribute delays its messages.
  - Flows: a message the clock never reached fails the test and is named, with how far to advance. The cap of 50
    counts one chain of messages, or the receives of one message, and no longer all deliveries of the test.
  - Flows with moto: subscriptions, filter policies, rules and notifications decide who gets a message. A queue's
    consumer gets what the queue received (also from SNS, EventBridge, S3, and what was there before `story.on`),
    no longer what the request said. A consumer of a topic, bus or bucket that calls no function gets every
    message, as before.
  - Flows with moto: a message to a topic or bus that no subscription or rule accepted fails the test when a
    consumer waits behind one. `story.dropped("sns:orders")` says that it is meant to be dropped. For S3 it fails
    only while the consumer has had nothing.
  - Flows: a `s3:` consumer also gets the events of `CopyObject`, `CompleteMultipartUpload`, `DeleteObject` and
    `DeleteObjects`, and a `sns:` consumer those of `PublishBatch`. A handler that is for new objects only says
    `story.on(..., events=["ObjectCreated:*"])`.
  - S3 events are version 2.7 and have `versionId` in a bucket with versioning. An EventBridge event has the
    entry's own `Time`.
  - With moto, `ListObjects` and `ListObjectsV2` return at most 1,000 keys whatever `MaxKeys` says, as S3 does
    (`limits=False` switches it off).
  - With moto, a message to a topic without a subscription, or an event no rule of its bus fits, fails the test
    when a consumer sits behind any other subscription or rule. A handler on a topic, bus or bucket that calls
    functions, but not this one, fails the test.
  - `story.on("kinesis:...")` is a source now; it used to be a TypeError.
- **Limits**
  - The limits layer has 43 more rules (57): a DynamoDB item over 400 KB, a batch over 25 writes or 100 keys in
    all tables together, one item twice in a batch or a transaction, an SQS or SNS batch over its total size,
    empty or with one `Id` twice, EventBridge entries over 1 MB, a Lambda payload over 6 MB (1 MB for `Event`),
    1,001 keys in `DeleteObjects`, part number 10,001, Kinesis and Textract sizes. They fail at once, without a
    release of warnings: a test that sends such a request would have failed on AWS. Switch: `"limits": "warn"` or
    `false` in the mock file, `Kit(limits=...)`, or ini `mockkit_limits` for the whole run. All rules, their
    source and whether AWS was seen doing it: [limits](docs/limits.md).
  - Message attributes count toward the size of an SQS or SNS message.
  - `Error.Message` of a refused request is AWS's text only. mockkit's explanation is in
    `ResponseMetadata.HTTPHeaders["x-mockkit-limit"]` and in the failure report.
  - With moto, `MaxKeys`, `MaxParts` and `MaxUploads` over 1,000 give pages of 1,000, as on AWS.
  - `SendMessage` with `DelaySeconds` to a FIFO queue, and `PutItem` with an empty set, get AWS's error; a
    `PutEvents` entry whose `Detail` is no JSON object fails with `MalformedDetail` in a stub's answer.
  - An entry of `SendMessageBatch` with a `DelaySeconds` outside 0 to 900 is in `Failed` of a stub's answer, as on
    AWS.
  - `limits` of nested mocks: the innermost one that has a switch decides (before: all had to have the limits on).
- **Stubs and answers**
  - A key of a map in a stub's answer must be a value the botocore model lists, as a value already must, and only
    `{mysql_host}`, `{mysql_port}` and `${name}` count as placeholders, not every text with a brace. Switch:
    `"open_enums": true` in the stub.
  - An error stub with no `status` gets the documented one for more codes: S3 `InternalError` 500, `SlowDown` 503,
    `PreconditionFailed` 412, KMS `KMSInternalException` 500, a `HeadObject` code `"404"` 404,
    `AccessDeniedException` 403 where the service does not speak AWS JSON. SDK clients now retry those that they
    retry against AWS. A `status` in the stub wins.
  - The code sees the error code AWS sends: `AWS.SimpleQueueService.NonExistentQueue` for a stub that says
    `QueueDoesNotExist`, `DBInstanceNotFound` for `DBInstanceNotFoundFault`. `client.exceptions...` still catches
    it. A stub may use either name.
  - A stubbed success has the HTTP status of its operation: 204 for S3 `DeleteObject`, 201 for Lambda
    `CreateFunction`.
  - A stub for a Lambda `Invoke` whose `match` says `InvocationType` `Event` or `DryRun` does not load when its
    response has a `Payload`: AWS never sends one. A function given with `kit.answer` does not run for `DryRun`.
  - A stub's `region` is compared with the Region the call is signed for: `us-east-1` for Support and Billing from
    any client. A `region` a global service is not signed for (IAM with `eu-west-1`) is a note at the end of the
    run.
  - `kit.expect_no_stub()` counts only calls of the thread that entered it. `any_thread=True` gives the old
    behaviour.
  - Stubbed errors on async clients (aiobotocore, aioboto3) go through the client's retry decision, so a call
    count can rise.
- **MySQL, Data API, Secrets Manager**
  - A MySQL server with `"role": "reader"` refuses a write with error 1290, as an Aurora reader does. A stub with
    an `error` still wins; leave `role` out for a writer.
  - `SELECT @@name` for a variable mockkit does not know is error 1193, not NULL, and the message asks for a stub;
    Aurora's own variables exist only with `"flavor": "aurora"`. A stub for the statement wins.
  - A MySQL `error` stub without `state` gets the SQLSTATE of its number (1062: `23000`), so mysql-connector
    raises `IntegrityError` where it raised `DatabaseError`. Give `state` to choose another.
  - `rds.iam_user()` also checks that the token was made for the mock server's address, or for `host=` / `port=`,
    and the Region (`region=`, or the one in the RDS name).
  - `rds-data` calls with a `transactionId` that was committed, rolled back, or (when the test has a
    `BeginTransaction` stub) never begun get `TransactionNotFoundException`. Off with `limits=False`.
  - A `data_api` stub sends `columnMetadata` only when the request has `includeResultMetadata=True`, as AWS does.
  - `rds.execute_statement(as_json=True)` and a `data_api` stub asked for JSON have no `columnMetadata`.
- **HTTP, SigV4, OpenSearch**
  - With `sigv4_credentials` or `require_sigv4`, a request is refused when its `Authorization` header is not a
    whole `AWS4-HMAC-SHA256` header, when `host` or an `x-amz-*` header is not signed, when the day in the
    credential scope is not the day of the request, or (`aoss`, `s3`) when `x-amz-content-sha256` is missing.
    Presigned URLs are verified too: signature, `X-Amz-Expires` (1 to 604800) and expiry. `require_sigv4` without
    credentials checks all of this but the access key and the signature. Switch: leave both settings out.
  - Signatures age with `kit.clock`: after `advance(minutes=16)` one the code kept is refused, one it makes then
    is fresh (botocore signs at the clock's time while a server that checks signatures runs).
  - A `sigv4_service` stub no longer matches a header of another kind (`Bearer ...`) that has
    `Credential=.../aws4_request` in its text.
  - A `_bulk` stub that gives no `items` (no body, or an object without `items`) gets them computed; before, it
    answered as written. A stub with `items`, another status or `"errors": true` is untouched. The item count
    check now also sees a `_bulk` body of one `delete` line.
- **JSON cases and jobs**
  - JSON cases: `$json` and `$unordered` in an expected output compare exactly, like the rest of the output;
    `"partial": true` allows extra keys inside them too. `$json` fails on a value that is not text. In a stub's
    `match` nothing changes.
  - JSON cases: `raises` with the type `Exception`, `BaseException` or `object` needs a `match`; a dotted type
    (`botocore.exceptions.ClientError`) must also come from that module (before, only the last part counted); an
    `input` that does not fit the function's parameters is reported as an input mistake and never counts as the
    expected error.
  - Checks that check nothing are refused when the file loads: an empty `expect` or an empty part of it, an empty
    `$regex`, an empty `match` in `raises`, `"output": {}` with `partial`, and an `$exists` that is not `true` or
    `false` (also in `expect` and in `verify(match=...)`; `"false"` used to mean "present").
  - A key given twice in one object of a cases file, a mock file or a `response_file` is a load error that names
    the key and its place. JSON readers keep the last one, so a whole `cases` list could vanish.
  - `mockkit.jobs`: each `execution()` and `textract_job()` answers one start, so two jobs in one test get their
    own ids. Code that starts more jobs than the test declares fails with "used up": call the function once per
    job. The execution ARN now follows `state_machine_arn` (give `arn=` for another one), and a `SUCCEEDED`
    execution always has `output` (`null`).
- **Conformance**
  - An entry of `conformance/known-differences.json` names its mode and what mockkit answers instead; it excuses
    that difference only.
  - The conformance page compares error texts and names those that are not AWS's; docs/limits.md calls an error
    text recorded only when the AWS snapshot holds it.
- **This repository's checks**
  - With `MOCKKIT_NO_SKIPS=1` (this repository's CI) an xfailed test fails the run, as a skipped one does. Users'
    projects are not affected.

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
  is unsigned or signed for another service or badly (403) and fails the test.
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
  these options a consumer behaves as before (one record per call).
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
- **Flows**
  - The poller's options hold with every `story.delivery`; `"twice"` hands a handled batch over again;
    `story.deliver` hands over one batch. New in `story.on`: `mode="poller"` / `"direct"`, `visibility_timeout=`,
    `delay_seconds=`. FIFO: a failed message blocks its group, records carry `SequenceNumber`. The context has
    `client_context` and `identity`; Lambda's documented environment variables are set; `timeout` is checked
    against 1,800 seconds and also counts real seconds when given.
  - Asynchronous consumers: `retry_waits=True` (one and two minutes of `kit.clock`), `dead_letter=`,
    `on_failure=`, `timeout=`, `function_name=`; `"lambda:name"` as a source for `Invoke` with
    `InvocationType="Event"`.
  - `with kit.clock.frozen():` shows the test's clock to the code under test through time-machine or freezegun
    (not dependencies).
  - `kit.calls[...].attempt` and `.waited`: the SDK's retries and the backoff it would have slept.
  - `story.on("sns:orders", ..., function_name="mailer")`: the handler is the function moto's subscription, rule
    or notification names. moto's own Lambda (docker) is not started.
  - `mockkit.subscription`, `mockkit.rule`, `mockkit.notification`; `gsi`, `lsi`, `ttl` for `mockkit.table`;
    `visibility_timeout`, `delay_seconds`, `dead_letter`, `max_receive_count`, `content_based_deduplication` for
    `mockkit.queue`. The same in a mock file's `resources`.
  - A poller without `max_receive_count` follows the RedrivePolicy of its queue in moto.
  - A queue can be named by its ARN in `story.on`.
  - Events for what starts a function: `mockkit.sources` builds API Gateway REST (1.0) and HTTP API (2.0)
    requests, function URL and load balancer requests, DynamoDB Streams and Kinesis batches, scheduled rules,
    EventBridge Scheduler, S3 copy, multipart, post and delete events and `s3:TestEvent`. A test compares each
    with an AWS sample ([guide](docs/event-sources.md)).
  - `mockkit.invoke(handler, event)` calls a Lambda handler with a context object. For an HTTP request it checks
    the answer against the format AWS documents (a dict as `body` is a 502 behind a REST API) and returns
    `.status`, `.headers`, `.json()`.
  - `story.on("dynamodb:orders", ...)` gets the stream records of the writes to a moto table (`mockkit.table(...,
    stream=True)`), and `story.on("kinesis:clicks", ...)` those of `PutRecord` and `PutRecords`. Delivery follows
    Lambda: in order per shard, a failing batch holds up its shard, `retries`, `bisect_on_error`,
    `report_batch_item_failures`, `on_failure`.
  - `story.on("schedule:nightly", ...)` and `story.tick("nightly", at=...)` fire a scheduled function once.
- **Rough weather**
  - Rough weather: `pytest --mockkit-weather=rough` does to your code what AWS documents it may do: a message
    comes twice or out of order, a read after a write is stale, one entry of a batch is not done, a call is
    throttled once, a receive gets fewer messages, a page is empty. Correct code still passes. A failed test shows
    the seed, what was done and the command that repeats it (`--mockkit-seed`). One test or file: marker
    `weather=`, key `weather`; one effect: by its name ([weather](docs/weather.md)).
  - `Kit(weather=..., seed=...)` and `kit.weather.applied`.
- **Limits**
  - `"limits": true | "warn" | false` in a mock file, `Kit(limits="warn")`, ini `mockkit_limits`. The test's own
    file wins.
  - With moto, an SNS topic's `MaximumMessageSize` (up to 1 MiB) is the limit of `Publish` and `PublishBatch`.
  - When code catches a limit error and goes on, the "unused stub" failure names the refused call and the limit.
  - [AWS limits](docs/limits.md): one table of every limit checked, made from the data file.
- **Permissions, Region, account**
  - `"deny": [{"action": "dynamodb:PutItem", "resource": "arn:aws:dynamodb:*:*:table/orders"}]` in a mock file,
    `Kit(deny=...)`, on the marker, or `mockkit.deny(...)`: such a call gets the service's own access-denied error
    (code, status and AWS's message, which names the action) before any stub or moto. A rule that can never match
    does not load; a rule no call hit fails the test. Calls the test makes itself are not refused; `with
    mockkit.as_role():` asks as the role.
  - `"policy"`: the role's IAM policy document, or the path of one. What no statement allows is refused and a
    `Deny` wins. A policy with `Condition`, `Principal` or variables does not load, because mockkit cannot
    evaluate them. Not a replacement for a deployed test: [permissions](docs/permissions.md).
  - `region` and `account` on a table, queue or topic in `resources`: a client in another Region or account does
    not find it.
- **Stubs and answers**
  - `"strict_pages": true` on the pages of a listing: page N+1 is answered only for the token page N returned;
    code that drops the token gets no page and a message that shows it. Token names come from botocore's
    paginators.
  - `"complete": true` in a stub, or ini `mockkit_complete_answers`, refuses an answer that leaves out members the
    botocore model calls required; `"partial": true` lets one stub out.
  - `kit.expect_no_stub("sqs.SendMessage")` names the operation; nested blocks work.
  - "mockkit notes" at the end of the pytest run, and `note:` lines in `mockkit check`: an error code the
    operation does not declare, a recording made with a botocore more than 100 releases or more than one minor
    version away. No warning is raised.
  - `--mockkit-strict-age[=DAYS]` fails a test with such a recording, or with one older than DAYS. `mockkit
    doctor` says which to record again.
  - The payload of a local function that raises has `stackTrace`, as the Python runtime sends it.
- **MySQL, Data API, Secrets Manager**
  - A missing commit is noted: a MySQL connection that ends, or is still open at the end of the test, inside a
    transaction with writes is listed with its statements under "mockkit notes" at the end of the run.
    `"mysql_server": {"open_transactions": "fail"}` fails the test, `"ignore"` says nothing. The default becomes
    `"fail"` in the next minor release. A `*.cases.json` case with `raises` is never reported.
  - `rds.secret_stub(name, value, pending=..., previous=...)` answers by `VersionStage` and `VersionId`; with
    `value` alone it is the same plain stub as before.
  - MySQL session settings are followed: `SET [SESSION] TRANSACTION READ ONLY`, `SET SESSION wait_timeout = 60`,
    and `SELECT @@name` reads back what `SET SESSION` wrote. A savepoint that is gone is error 1305.
  - MySQL transactions: the autocommit and in-transaction flags follow the statements; `kit.mysql.committed` and
    `kit.mysql.rolled_back` list what was saved and undone. Guide: [MySQL](docs/mysql.md).
  - MySQL failover: `{mysql_reader_host}`, `{mysql_reader_port}`, `{mysql_reader_url}` are a second endpoint with
    the other role; `kit.mysql.failover()` closes live connections and swaps the roles.
  - MySQL faults: `{"connect": true, "error": {"code": 1040, ...}, "times": 2}` for the login, `after_rows` for a
    connection lost in a result set, `kit.mysql.down()`, `kit.mysql.drop_connections()`, and
    `kit.clock.advance(hours=9)` for `wait_timeout`.
  - `kit.clock.advance(minutes=16)` expires an RDS IAM token; `kit.clock.elapsed()` is the time the test has
    moved.
  - MySQL column types `BLOB`, `BINARY`, `VARBINARY` (base64 text in a mock file) and `... UNSIGNED`.
  - `rds.paused_then_available(stub, pauses=1)`: `DatabaseResumingException`, then the stub's answer.
  - A `data_api` stub follows `formatRecordsAs` and `includeResultMetadata` and refuses a result over 1 MiB.
- **HTTP, SigV4, OpenSearch**
  - Mock-file keys (also on `Kit`, `HttpMock` and the marker) `"require_sigv4": "es"` and `"sigv4_credentials":
    {"access_key": ..., "secret_key": ..., "session_token": ...}`.
  - `osk.bulk_stub()` without an answer: one item per action, in order, with ids, `_version`, `_seq_no` and
    status; `errors={"id": osk.error(...), 0: ...}` (`"bulk_errors"` in a mock file) makes actions fail, and an
    entry that fits no action fails the test.
  - `"opensearch": {"store": true}` (or documents to start with) keeps documents with their sequence numbers: a
    stale `if_seq_no` gets 409 `version_conflict_engine_exception`; a search on a point in time or scroll that is
    not open gets 404. Search hits still come from stubs.
  - `"opensearch": {"serverless": true}` (or `"search"`, `"timeseries"`, `"vectorsearch"`) refuses the APIs
    OpenSearch Serverless does not have, such as `/_scripts`; the list is
    `src/mockkit/data/opensearch-serverless.json`, from AWS's page, with the date it was read.
- **JSON cases and jobs**
  - `mockkit.jobs`: `textract_job` follows `ClientRequestToken` (same token, same `JobId`; other parameters,
    `IdempotentParameterMismatchException`), serves pages of the `MaxResults` the code asks for (1,000 blocks at
    most) and can read the first page again; kinds `"expense"` and `"lending"`; `execution(name=...)`;
    `StopExecution` for an execution that ends `ABORTED`; `sync_execution()` for `StartSyncExecution` of an
    Express state machine.
  - Two stub keys behind it, also for hand-written mock files: `"idempotent": "ClientRequestToken"` and `"paged":
    {"list": "Blocks", "size": 1000}`.
  - JSON cases: an `async def` function is awaited.
  - Docs: what each operator checks in a JSON case, how to check the code of an AWS error, how to say how often a
    call may happen, long jobs, and where the TestState API fits.
- **Conformance**
  - Conformance runs in three modes: with moto, with stubs (only what mockkit decides itself is compared, never
    the stub's own answer) and as a flow (what a `story.on` consumer is handed).
    [docs/conformance.md](docs/conformance.md) says for each rule and mode equal, differs, not applicable with the
    reason, or waiting for AWS; nothing is "unverified" any more.
  - 19 conformance cases (Lambda `Invoke` and SQS batches, S3 events, EventBridge rules, FIFO groups, message
    delay, an old receipt handle, an empty DynamoDB page) are written with their set-up and wait to be recorded on
    AWS.
  - New AWS snapshots keep the request id of every call and the workflow run that recorded them; a snapshot
    without them fails. The first 36 have none and are shown as "no request id". How to check one:
    `conformance/AWS-SETUP.md`.
- **This repository's checks**
  - The definition of done is frozen and has a page: [what is frozen, what stops which cheat, how to dispute a
    check](docs/definition-of-done.md). `CODEOWNERS` covers settings files in any folder, `src/mockkit/data/` and
    `src/mockkit/schema/`, and is compared with `tools/freeze-list.json`.
  - A `dod-guard` job, taken from the default branch, fails a pull request that touches a frozen path until a code
    owner sets the label `dod-change` after the last push. `.github/ruleset-main.json` and
    `.github/actions-policy-dod-guard.json` are for the owner to import.
  - CI refuses stray settings files (`conftest.py`, `.coveragerc`, `ruff.toml`, ...), names `pyproject.toml` in
    every command, and checks from outside pytest that every test ran and passed, that no file has fewer tests
    than before, and that a test that must fail does fail.
  - `tools/dodlock.py`: `freeze` and `verify [--run]` for an agent on your machine, with the outcomes done, not
    done and disputed (`DOD-CHANGE-REQUEST.md`).
  - `limits.json` is compared with a frozen table and with the errors AWS answered; `pragma`, `type: ignore` and
    `noqa` in `src/` may become fewer, not more.
  - Mutation testing also covers `spec.py`, `events.py` and `cases.py` (no score yet), with one score per module.
  - A weekly workflow opens the botocore update as its own pull request with the services walk and the conformance
    run in its text.
  - The proof that a run was real is a job of its own; symbolic links, stub files, package data and unlisted names
    in the root are refused.

### Fixed
- **Flows**
  - The poller: one id listed twice in `batchItemFailures` returns the message once; an answer that is not JSON
    returns the batch; `ApproximateFirstReceiveTimestamp` stays on a redelivery; `dead_letter=` without
    `max_receive_count=` is refused at `story.on`.
  - A flow keeps every message a producer sends from a thread pool.
  - `receive_message` with `WaitTimeSeconds` on an empty moto queue ends inside `kit.clock.frozen()`, after as
    many real seconds.
  - An upload over boto3's multipart threshold (8 MB) reaches the S3 handler, with the right size, once.
  - In a flow with moto, a disabled EventBridge rule and a rule with only a schedule deliver no event.
- **Limits**
  - `BatchWriteItem` (25) and `BatchGetItem` (100) were counted per table; AWS counts all tables together.
- **Permissions, Region, account**
  - `--mockkit-record` with an async client (aiobotocore, aioboto3) and a streaming body (S3 `GetObject`, Lambda
    `Invoke`) raised a `TypeError`. The body is awaited and recorded, and the code can still read it.
- **Stubs and answers**
  - Async clients can read a stubbed S3 `Body` and Lambda `Payload` (`await body.read()`, `async with`, `async
    for`).
  - `{"$b64": ...}` inside an event-stream chunk was delivered as JSON text; it is bytes now, and refused when it
    is not base64.
  - `region` on a stub for IAM, Route 53, CloudFront and other global services never matched.
- **MySQL, Data API, Secrets Manager**
  - `rds.data_api_error` takes the status from botocore's model: `DatabaseUnavailableException` is 504 (and is
    retried), `AccessDeniedException` 403, `DatabaseNotFoundException` 404.
  - `{mysql_host}` and `{mysql_port}` are filled in inside a secret's JSON text too, as docs/mysql.md showed.
  - A number that does not fit its column is named at load, not a raw `struct.error`.
- **HTTP, SigV4, OpenSearch**
  - SigV4 verification refused good requests: a gzip body (`http_compress=True`), a space in the query sent as `+`
    (opensearch-py), a `Date` header instead of `x-amz-date`, and S3 uploads with `x-amz-content-sha256:
    STREAMING-...`.
- **JSON cases and jobs**
  - `{"$exists": true}` inside `expect.tables` and `expect.queues` works (it never matched).
  - `textract_job`: a job whose last status is `IN_PROGRESS` keeps answering it, and carries no blocks.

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
