# Requests, streams and schedules

What starts a Lambda function, how a test starts it, and which AWS sample the event equals field by field.

```python
from mockkit import sources
```

| Source | In a test | The handler gets | AWS sample |
|---|---|---|---|
| API Gateway REST API | `mockkit.invoke(fn, sources.rest_api("POST", "/orders", json={...}))` | payload 1.0 | [AwsProxy](../tests/aws_samples/AwsProxy.json), [docs](../tests/aws_samples/docs-RestApi.json) |
| API Gateway HTTP API | `mockkit.invoke(fn, sources.http_api("GET", "/orders/7", route="GET /orders/{id}"))` | payload 2.0 | [HttpApi](../tests/aws_samples/HttpApi.json) |
| Function URL | `mockkit.invoke(fn, sources.function_url("GET", "/?q=1"))` | payload 2.0 | [docs](../tests/aws_samples/docs-FunctionUrl.json) |
| Load balancer | `mockkit.invoke(fn, sources.alb("GET", "/", multi_value=False))` | `requestContext.elb` | [one value](../tests/aws_samples/ALBRequest.json), [several](../tests/aws_samples/powertools-AlbMultiValue.json) |
| DynamoDB stream | `story.on("dynamodb:orders", text, fn)` with moto, or `sources.dynamodb_stream("orders", Change(new={...}))` | `Records` with `Keys`, `NewImage`, `OldImage` | [DynamoDBUpdate](../tests/aws_samples/DynamoDBUpdate.json) |
| Kinesis stream | `story.on("kinesis:clicks", text, fn)`, or `sources.kinesis("clicks", {"n": 1})` | `Records` with Base64 `data` | [Kinesis](../tests/aws_samples/Kinesis.json) |
| EventBridge rule with a schedule | `story.on("schedule:nightly", text, fn)`, then `story.tick("nightly")` | `source: aws.events` | [ScheduledEvent](../tests/aws_samples/ScheduledEvent.json) |
| EventBridge Scheduler | `story.on("scheduler:nightly", text, fn)`, then `story.tick("nightly", input={...})` | the schedule's input | [captured event](../tests/aws_samples/powertools-Scheduler.json) |
| S3 upload, copy, delete | `mockkit.invoke(fn, sources.s3("ObjectRemoved:Delete", "invoices", "in/1.pdf"))` | version 2.7 record | [docs](../tests/aws_samples/docs-S3Put.json), [S3Delete](../tests/aws_samples/S3Delete.json) |
| S3 test event | `mockkit.invoke(fn, sources.s3_test_event("invoices"))` | an event with no `Records` | [docs](../tests/aws_samples/docs-S3TestEvent.json) |

A builder returns a plain dict, so change any field before you use it. Where the samples come from:
[tests/aws_samples](../tests/aws_samples/README.md). SQS, SNS, EventBridge events and S3 `PutObject` need no builder:
[a flow](flows.md) makes them from the calls of your code.

## A request and its answer

<!-- function: examples/events/test_order_events.py::test_an_order_sent_over_http_is_counted_as_a_sale -->
```python
def test_an_order_sent_over_http_is_counted_as_a_sale(story, mockkit, tables):
    """A customer orders through the API, and the sales figures follow."""
    story.on("dynamodb:orders", "the sale is counted", order_events.count_sales, report_batch_item_failures=True)
    request = sources.http_api("POST", "/orders", json={"sku": "kettle", "qty": 2}, route="POST /orders")
    created = story.when("Ann orders 2 kettles", mockkit.invoke, order_events.api, request)
    with story.then("the API says the order is created"):
        assert created.value.status == 201
    with story.then("2 kettles are sold"):
        assert tables.get_item(Key={"pk": "kettle"})["Item"]["sold"] == 2
```

The code and the fixtures are in [examples/events](../examples/events/order_events.py).

`mockkit.invoke(handler, event, function_name=None, timeout=3.0)` calls the handler with a copy of the event and a
context object, with [Lambda's environment variables](flows.md#the-context-and-the-environment) set. `timeout` is
measured on `mockkit.clock`. An error of the handler is raised in the test; on AWS the client would get a 5XX status.

For a request, `invoke` returns what the client gets: `.status`, `.headers` (any case; `.getlist("set-cookie")`),
`.body` (bytes), `.text`, `.json()`. For another event it returns the handler's own value.

The answer must have the format AWS documents, or the test fails and names the part:

| Front door | Must be there | A wrong format on AWS |
|---|---|---|
| [REST API](https://docs.aws.amazon.com/apigateway/latest/developerguide/set-up-lambda-proxy-integrations.html) | `statusCode` | 502 |
| [HTTP API](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-develop-integrations-lambda.html) | nothing: without `statusCode` the answer is the body of a 200 | 500 ([measured](https://github.com/floci-io/floci/pull/5985)) |
| [Function URL](https://docs.aws.amazon.com/lambda/latest/dg/urls-invocation.html) | nothing, as for an HTTP API | a 5XX status |
| [Load balancer](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html) | `statusCode`, `isBase64Encoded`, `headers` (or `multiValueHeaders`) | 502 |

In all of them `statusCode` is a whole number from 100 to 599, a header value is text, and `body` is text
(`json.dumps(...)`, not a dict). AWS may accept a little more than it documents; the check does not.

Request options: `json=` or `body=` (bytes are sent in Base64), `headers=`, `query=` (a list sends a name several
times), `region=`, `clock=`, and `authorizer=`, `stage_variables=` for API Gateway. `resource="/orders/{id}"`
(REST) and `route="GET /orders/{id}"` (HTTP API) fill `pathParameters` from the path.

## Streams

With `moto=["dynamodb"]`, a handler registered for `"dynamodb:orders"` gets the records of every later write to that
table. Turn the table's stream on: `mockkit.table("orders", stream=True)`, or `stream="KEYS_ONLY"` and so on.

`"kinesis:clicks"` gets what the code sends with `PutRecord` and `PutRecords`, answered by stubs or by
`moto=["kinesis"]` (`mockkit.stream("clicks", shards=2)` creates the stream).

The handler is called as Lambda's event source mapping calls it:

| Rule on AWS | `story.on` option |
|---|---|
| Records of a shard arrive in order, up to 100 in one event | `batch_size=100` |
| The function fails: its batch comes again, and the later records of that shard wait. Other shards go on | |
| By default there is no limit to the retries until the records expire (24 hours for DynamoDB) | `retries=None`; the test fails after 10 tries and shows each error |
| After the last retry the records are discarded and the shard goes on | `retries=2`; the test fails, because the records are lost, unless you set the next option |
| Discarded records leave a note, not the records, in a queue | `on_failure="lost"`; read `story.dead_letters("lost")` or handle it with `story.on("lost", ...)` |
| A failed batch is split in two, which costs no retry | `bisect_on_error=True` |
| The function names the records that failed; Lambda starts again at the lowest sequence number | `report_batch_item_failures=True` |
| A run longer than the function's timeout failed | `timeout=3`, by `mockkit.clock`; when you give it, real seconds count too |

Sources: [errors and retries](https://docs.aws.amazon.com/lambda/latest/dg/services-dynamodb-errors.html),
[partial batch responses](https://docs.aws.amazon.com/lambda/latest/dg/services-ddb-batchfailurereporting.html),
[defaults and limits](https://docs.aws.amazon.com/lambda/latest/api/API_CreateEventSourceMapping.html).

An error of the function does not fail the test by itself: Lambda tries again. With `story.delivery = "twice"` the
records the function has handled arrive once more; Lambda may do that too. With `"manual"`,
`story.deliver("dynamodb:orders")` runs the function once, for the next batch of a shard. A batch that fails is the next
one again, and the `Result` holds the function's error.

## Schedules

`story.tick("nightly", at=datetime(2026, 12, 24, 1, 30, tzinfo=timezone.utc))` sets `mockkit.clock` and fires the schedule
once. Without `at` it fires at the clock's time. EventBridge calls the function asynchronously, so
[`retries`, `on_failure` and the rest](flows.md#functions-called-asynchronously) work here too. mockkit does not read
`rate(...)` or `cron(...)`: the test says when.

A Scheduler schedule without an input sends an event whose `detail` is the text `"{}"`, not an object. One made in the
console with an empty payload sends `{}`: use `input={}`. Words such as `<aws.scheduler.scheduled-time>` in the input
are [filled in](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-context-attributes.html).

## Limits

- moto keeps one shard per table, so one bad item holds up the whole table. On AWS it holds up its own shard.
- DynamoDB writes no record for a write that changes nothing. mockkit drops such a record of moto only when the
  stream has both images; with the other view types it still arrives.
- `on_failure` takes a queue name. SNS topics, S3 buckets, record age, batching windows, tumbling windows, parallel
  batches per shard and event filters are not simulated.
- `sources.s3` builds the events of copies, multipart uploads and deletes; in a flow only `PutObject` makes one.
- The object of a `DeleteMarkerCreated` event has no `eTag` here: AWS publishes no sample of it.
