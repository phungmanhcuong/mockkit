# Weather: what AWS is allowed to do

On a good day AWS delivers a message once, a read sees the last write, and a batch is done in full. AWS promises none of
that. Rough weather does to your code what AWS's documentation allows, and correct code still passes:

```bash
pytest --mockkit-weather=rough                      # a new seed each run, shown at the top
pytest --mockkit-weather=rough --mockkit-seed=7     # the same weather again
pytest --mockkit-weather=duplicate,stale_read       # only these
```

| Effect | What happens | To | Finds |
|---|---|---|---|
| `duplicate` | A handled message is delivered once more | messages in a [flow](flows.md): SQS, SNS, EventBridge, S3, `lambda:`, schedules; not FIFO, not streams | A handler that charges or mails twice |
| `reorder` | Two waiting messages change places | SQS and S3 messages in a flow; not FIFO | A handler that takes the last message for the latest |
| `stale_read` | The first read after a write answers as before the write | DynamoDB `GetItem`, `Query`, `BatchGetItem`, on a table or an index; never with `ConsistentRead` | Code that reads back what it just wrote |
| `partial_batch` | One entry of a batch is not done, and the answer says so | `BatchWriteItem`, `BatchGetItem`, `SendMessageBatch`, `PublishBatch`, `PutEvents` with two entries or more; not FIFO | Code that does not send the rest again |
| `throttle` | The first try is refused; the SDK tries again | every AWS call | A client with its retries off and no retry of its own |
| `fewer_messages` | A receive that asks for several messages gets one | SQS `ReceiveMessage` with `MaxNumberOfMessages` over 1 | A worker that takes "fewer than ten" for the end of the queue |
| `empty_page` | A page without items comes first, with a `LastEvaluatedKey` | DynamoDB `Query` and `Scan` with a filter | A loop that stops at an empty page |

Nothing happens without it. Run your tests twice in CI, once calm and once rough with a fixed seed, and now and then with a
new one.

## Switches

| Where | Example | Wins over |
|---|---|---|
| Marker | `@pytest.mark.mockkit(weather="rough", seed=7)`, `weather=["duplicate"]`, `weather="calm"` | all below |
| Mock file | `{"weather": "rough"}` at the top; of several files the first that has it | the command line |
| Command line | `--mockkit-weather=rough --mockkit-seed=7` | |
| Python | `Kit(weather="rough", seed=7)` | its files |

## A test that fails in rough weather

The report shows the seed, what was done, and the command that brings the same weather back:

```text
weather rough, seed 7; applied:
  throttle: dynamodb.PutItem got ProvisionedThroughputExceededException; the SDK tried again
  stale_read: dynamodb.GetItem on orders answered as before the last write
again: pytest "tests/test_orders.py::test_pack" --mockkit-weather=rough --mockkit-seed=7
```

The last line of the list is often the reason. Try the effects by name to be sure. In a test, `mockkit.weather.applied` is
the list and `mockkit.weather.seed` the seed.

The seed and the test's name decide, so one test alone, or under pytest-xdist, meets the same weather. Only threads that
make the *same* call at the same time can change places.

## Why correct code passes

- **Once.** Each effect strikes once for each operation, queue or table in a test. With `rough` the seed picks the first,
  second or third chance (the first half of the time); an effect you name takes the first.
- **Not your test.** Calls written in the test file itself or in a `conftest.py`, and everything in the Given and Then steps
  of a [story](writing-stories.md), in every thread, are left alone: they prepare the test and look at the result. So keep the code under
  test out of the test file, or the weather passes it by.
- **Your timing.** `story.delivery = "twice"` or `"manual"` says how often a message comes; then there is no `duplicate`.
- **A second later** by `mockkit.clock`, every read sees the write. AWS says "after a short time".

## With stubs

A stub is used once for one call of your code, whatever the weather does to its answer:

| Effect | The stub's answer |
|---|---|
| `throttle` | Is given to the second try. The refused try is not in `kit.calls`, so `verify` and `times` count as on a calm day. A client that does not retry gets the error; its own next call gets the stub |
| `partial_batch` | Lacks one entry. When your code sends that entry again, alone or among others and with any `Id`, mockkit answers it |
| `fewer_messages`, `empty_page` | The rest is the answer to the next receive, or to the request with the `LastEvaluatedKey` |
| `stale_read` | Waits for the next same read; the first one gets what a stub answered before the write. Without an earlier read there is no old answer |

What your code does because of the weather is a call like any other: sending the rest again is a second `BatchWriteItem`, and
a message that comes twice runs the handler twice. A test that counts these calls, or a stub with `"times": 1` for something
a handler does each time, fails. Mark such a test `weather="calm"`, or check the result and not the number of calls.

With [moto](flows.md#moto), an entry that is left out really is not written, and a stale read shows moto's items as they
were before the last write. HTTP and MySQL stubs have no weather.

## What AWS says

| Effect | For | AWS says |
|---|---|---|
| `duplicate` | SQS standard queue | ["more than one copy of a message might be delivered"](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues.html) |
| `duplicate` | SNS standard topic | ["occasionally more than one copy of a message is delivered"](https://aws.amazon.com/sns/features/) |
| `duplicate` | EventBridge rule, also one with a schedule | ["the same rule can run more than once for a single event or scheduled time"](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-troubleshooting.html) |
| `duplicate` | EventBridge Scheduler | ["EventBridge Scheduler provides at-least-once event delivery to targets"](https://docs.aws.amazon.com/scheduler/latest/UserGuide/what-is-scheduler.html) |
| `duplicate` | asynchronous Lambda, also behind SNS, S3 and EventBridge | ["your function may receive the same event multiple times, even if no error occurs"](https://docs.aws.amazon.com/lambda/latest/api/API_Invoke.html) |
| `reorder` | SQS standard queue | ["messages may occasionally arrive out of order"](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues.html) |
| `reorder` | S3 events | ["Event notifications aren't guaranteed to arrive in the same order that the events occurred"](https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-content-structure.html) |
| `stale_read` | a read without ConsistentRead, on a table or an index | ["the responses might not reflect the results of a recently completed write operation"](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.ReadConsistency.html) |
| `partial_batch` | BatchWriteItem | ["the failed operations are returned in the UnprocessedItems response parameter"](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BatchWriteItem.html) |
| `partial_batch` | BatchGetItem | ["If a partial result is returned, the operation returns a value for UnprocessedKeys"](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BatchGetItem.html) |
| `partial_batch` | SendMessageBatch | ["you should check for batch errors even when the call returns an HTTP status code of 200"](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessageBatch.html) |
| `partial_batch` | PublishBatch | ["you should check for batch errors even when the call returns an HTTP status code of 200"](https://docs.aws.amazon.com/sns/latest/api/API_PublishBatch.html) |
| `partial_batch` | PutEvents | ["The successfully and unsuccessfully ingested events results"](https://docs.aws.amazon.com/eventbridge/latest/APIReference/API_PutEvents.html) |
| `throttle` | any call | ["Throttling errors mean the service actively rejected your request due to rate limits"](https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html) |
| `fewer_messages` | ReceiveMessage | ["fewer messages might be returned"](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ReceiveMessage.html) |
| `empty_page` | Query with a filter | ["A Query operation can return an empty result set and a LastEvaluatedKey if all the items read for the page of results are filtered out"](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_Query.html) |
| `empty_page` | Scan with a filter | ["a scan result can result in no items meeting the criteria"](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_Scan.html) |

The error of a throttled call is the service's own: `ProvisionedThroughputExceededException` for DynamoDB and Kinesis,
`TooManyRequestsException` (429) for Lambda, `SlowDown` (503) for S3, `RequestThrottled` for SQS, `RequestLimitExceeded`
for EC2, else `ThrottlingException`. SQS answers with status 403 here, although its API page says 400: with 400, boto3's
default retry mode would not try again. Codes, statuses and pages:
[weather.json](../src/mockkit/data/weather.json).

Not simulated: a message in its place but much later, an SNS topic out of order, a stale `Scan`, more than one entry of a
batch, partial `PutRecords`, two throttles in a row.
