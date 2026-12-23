# Testing a whole flow

A flow is a chain of steps that depend on each other: an order is **placed**, then **packed**, then **shipped**. Each
step works alone, and the chain can still break where one step hands its data to the next. A flow test runs the whole
chain and names the link that broke.

<!-- function: examples/flows/test_order_flow.py::test_an_order_is_packed_and_shipped -->
```python
@pytest.mark.parametrize("delivery", ["after", "at_once", "twice"])
def test_an_order_is_packed_and_shipped(story, mockkit, orders, delivery):
    """An order is shipped once and mailed once, however its messages are delivered."""
    story.delivery = delivery
    story.given("12 kettles are in stock", run=lambda: mockkit.table("inventory", {"pk": "SKU#kettle", "qty": 12}))
    story.given("the carrier sells label L-77 for 1500 g", stub="carrier/label_L77")
    story.given("Ann can be mailed her tracking number", stub="mail/mail_to_ann")
    story.on("pack", "the warehouse packs the order", fulfilment.pack_handler)
    story.on("ship", "the order is shipped", fulfilment.ship_handler)
    order = story.when("Ann orders 2 kettles", fulfilment.place_order, "kettle", 2, ANN)
    with story.then("the order is shipped with label L-77"):
        saved = orders.get_item(Key={"pk": f"ORDER#{order.value}"})["Item"]
        assert (saved["status"], saved["label_id"]) == ("SHIPPED", "L-77")
    with story.then("the carrier and the mail both name Ann's order"):
        assert {c["json"]["order_id"] for c in mockkit.http.calls} == {order.value}
```

`orders` is a fixture in the same [example file](../examples/flows/test_order_flow.py), which is marked
`@pytest.mark.mockkit(moto=["dynamodb", "sqs"])`. For `story.given`, `when`, `then` and `Result` (`.value`,
`.raised(...)`), and where `stub="carrier/label_L77"` is looked up, see [Writing stories](writing-stories.md).

You call only the first step. mockkit takes the messages it sends and runs the next step with them.

## Contents

- [Connect the steps](#connect-the-steps)
- [Routing: subscriptions, rules and notifications](#routing-subscriptions-rules-and-notifications)
- [When messages arrive](#when-messages-arrive)
- [An SQS poller: batches, retries, dead-letter queue](#an-sqs-poller-batches-retries-dead-letter-queue)
- [Functions called asynchronously](#functions-called-asynchronously)
- [Time](#time)
- [When a link breaks](#when-a-link-breaks)
- [Remember what earlier steps saved](#remember-what-earlier-steps-saved)
- [Limits](#limits)

## Connect the steps

`story.on(source, text, handler)` says which function handles the messages from a source. Call it before the `when`.

| Source | The handler gets a message when the code calls | Example |
|---|---|---|
| `"pack"` or `"sqs:pack"` | SQS `SendMessage`, `SendMessageBatch` | queue named `pack` |
| `"sns:orders"` | SNS `Publish`, `PublishBatch` | topic named `orders` |
| `"events:default/OrderPlaced"` | EventBridge `PutEvents` | one detail type; `"events:default"` takes all |
| `"s3:invoices/in/"` | S3 `PutObject`, `CopyObject`, `CompleteMultipartUpload`, `DeleteObject(s)` | keys that start with `in/`; `"s3:invoices"` takes all. `events=["ObjectCreated:*"]` leaves out the deletes |
| `"lambda:tax"` | Lambda `Invoke` with `InvocationType="Event"` | function named `tax`; the payload is the event |
| `"dynamodb:orders"`, `"kinesis:clicks"` | A DynamoDB write (moto), Kinesis `PutRecord(s)` | [streams](event-sources.md#streams) |
| `"schedule:nightly"` | nothing: the test calls `story.tick("nightly")` | [schedules](event-sources.md#schedules) |

HTTP requests, and the options of streams, are in [Requests, streams and schedules](event-sources.md).

The handler is called with one message, `handler(event, None)`, unless you ask for
[a poller](#an-sqs-poller-batches-retries-dead-letter-queue) or, with `timeout=` or `function_name=`, for the
[context](#the-context-and-the-environment). The event has the fields and types of the sample events AWS publishes with SAM CLI; a test compares them. A message the service refused (an error, or a failed entry of
a batch) is not delivered. A queue has one handler; a topic, bus or bucket can have several.

This table is for stubs. When moto holds the queue, topic, bus or bucket, its subscriptions, rules and notifications
decide who gets a message: see [routing](#routing-subscriptions-rules-and-notifications).

## Routing: subscriptions, rules and notifications

With moto a message goes where your infrastructure sends it:

<!-- function: examples/events/test_order_routing.py::test_only_orders_reach_the_warehouse -->
```python
@pytest.mark.mockkit(moto=["sns", "sqs"])
def test_only_orders_reach_the_warehouse(story, mockkit):
    """The warehouse packs orders. A refund on the same topic is not for it."""
    topic, packed = mockkit.topic("sales"), []
    mockkit.queue("pack")
    mockkit.subscription("sales", "pack", filter_policy={"kind": ["order"]})
    story.on("pack", "the warehouse packs", lambda event, context: packed.append(sns_message(event)))
    story.when("Ann orders", publish, topic, "order", {"id": 1})
    story.when("Bob returns a kettle", publish, topic, "refund", {"id": 2})
    with story.then("only the order is packed"):
        assert packed == [{"id": 1}]
        assert story.dropped("sns:sales") == ['{"id": 2}']
```

| Consumer | Gets |
|---|---|
| `story.on("pack", ...)` | what moto put into the queue, whoever sent it: `SendMessage`, a topic (in the SNS envelope, or bare with raw delivery), a rule, a bucket, a redrive. Also a message that was there before |
| `story.on("sns:orders", ..., function_name="mailer")` | what the subscription of the function `mailer` accepts |
| `story.on("events:shop", ..., function_name="react")` | the events a rule with this function as target matches (its `Input`, `InputPath` or `InputTransformer` applied) |
| `story.on("s3:files", ..., function_name="scan")` | the events and keys a notification to this function lists |
| one of the last three, and the topic, bus or bucket calls no function at all | every message sent there, as with stubs |

- `function_name` is a name or an ARN. Without it, the handler's own name counts, or the only function and handler left.
  If that is not clear, or a handler is left over because its function is not subscribed, the test fails and lists the
  functions. moto's own Lambda (docker) is not used.
- A queue that exists in two Regions or accounts needs its ARN: `story.on("arn:aws:sqs:eu-west-1:123456789012:pack", ...)`.
- moto's matchers decide. A disabled rule, and a rule that has only a schedule, match no event.
- Permissions are not checked: on AWS the queue policy must allow SNS, EventBridge or S3 to send.

**A message nobody accepts fails the test**, if the test has a consumer behind the route that refused it. So does a
message to a topic with no subscription, or an event to a bus with no fitting rule, when a consumer of the test sits
behind any other subscription or rule: it often went to the wrong place.

```text
no subscription accepted this message: 'sns:sales' (sent in: Ann orders): {"id": 1}
    its attributes: {"kind": "oder"}
    filter policy of sqs:pack (MessageAttributes): {"kind": ["order"]}
    if it is meant to be dropped, say so after the step: assert story.dropped('sns:sales') == [...]
```

`story.dropped(source)` returns the bodies of such messages, in order, and tells mockkit that you know of them. `source`
is where they were sent (`"sns:sales"`, `"events:default/OrderPlaced"`, `"s3:files"`), or a consumer's own (`"pack"`) for
the messages its route refused, also when another one took them. For S3 it is a failure only while the consumer has
had nothing: other keys in a bucket are normal.

The set-up is boto3, or these helpers. What they make was there before the test, so they send no `s3:TestEvent`; a
`put_bucket_notification_configuration` of your own does, as S3 does.

| Helper | Makes |
|---|---|
| `mockkit.subscription(topic, to, filter_policy=None, filter_scope="attributes", raw=False)` | An SNS subscription. `filter_scope="body"` looks at the message, not at its attributes |
| `mockkit.rule(name, pattern, to, bus="default", enabled=True)` | An EventBridge rule with its targets, `to="audit"` or `to=["audit", "lambda:react"]`. The bus is made if it is not there |
| `mockkit.notification(bucket, to, events=["ObjectCreated:*"], prefix="", suffix="")` | One more notification of the bucket |

`to` is written as in `story.on`: `"pack"` a queue, `"lambda:mailer"` a function, `"sns:files"` a topic (notifications only).
A function need not exist. In a mock file: [`resources`](auto.md#resources).

With stubs only, nothing says which queue is subscribed to what, so routing is not evaluated: a consumer gets the
messages sent to its own source, by the table above.

## When messages arrive

Real queues give no promise about timing, so a flow should work with each of these:

| `story.delivery =` | What happens | Finds |
|---|---|---|
| `"after"` (default) | The step ends, then its messages are handled | Wrong or missing data between steps |
| `"at_once"` | Each message is handled before the sending code goes on | A message sent **before** the data it needs is saved |
| `"twice"` | Like `after`, and each message arrives two times | A customer charged or mailed twice |
| `"manual"` | Nothing is handled until `story.deliver("pack")` | What happens **between** two steps, e.g. a cancelled order |

To let a seed choose which message comes twice or out of order, in all your tests, see [weather](weather.md).

Run one test with several timings through `@pytest.mark.parametrize`, as above. On 15 planted bugs, `after` caught 13
(moto) and 14 (own stubs); `at_once` caught all 15 with both.

With `"manual"`, `story.deliver(source, times=1)` takes the one waiting message from that source and hands it over
`times` times. It returns the last `Result`, so a Then can check an expected error; the message does not wait again.
`source` is the text you gave to `story.on`. To test a retry, use `times=2`; only the last result is checked. For a
poller, one `deliver` is one batch of the waiting messages; what fails waits again.

```python
story.delivery = "manual"
story.on("pack", "the warehouse packs the order", pack_handler)
story.when("Ann orders 2 kettles", place_order, "kettle", 2, ANN)
packing = story.deliver("pack")
with story.then("packing is refused"):
    assert packing.raised(OrderCancelled)
```

## An SQS poller: batches, retries, dead-letter queue

Between a queue and a Lambda function sits a poller with rules of its own (AWS: *event source mapping*). Give
`story.on` any option of this table, or `mode="poller"` for the defaults, and the queue's consumer follows them:

| Option | Default | Meaning |
|---|---|---|
| `batch_size=5` | 10 | Up to so many waiting messages arrive in one event, as several `Records` |
| `report_batch_item_failures=True` | off | The handler's `{"batchItemFailures": [{"itemIdentifier": messageId}]}` says which messages go back |
| `max_receive_count=3`, `dead_letter="orders-dlq"` | the redrive policy of a queue in moto, else none | After three receives a message moves there; `dead_letter` needs the count. Read it with `story.dead_letters("orders-dlq")` or handle it with `story.on("orders-dlq", ...)` |
| `visibility_timeout=30` | that of `mockkit.queue(..., visibility_timeout=30)`, else at once | A message that goes back is visible again when `mockkit.clock` is 30 seconds after its receive. It must not be shorter than `timeout`; Lambda refuses that |
| `timeout=30` | 3 | Seconds the function may run, at most 1,800; see [the context](#the-context-and-the-environment) |
| `function_name="worker"` | the handler's name | In the context and the environment |
| `policy=WORKER` | the `policy` of the test | The function's own IAM role, for any kind of source ([permissions](permissions.md#one-role-for-each-function)) |

```python
story.on(
    "orders",
    "the warehouse packs the orders",
    pack_handler,
    batch_size=10,
    report_batch_item_failures=True,
    max_receive_count=3,
    dead_letter="orders-dlq",
    timeout=30,
)
```

| The handler | The messages |
|---|---|
| returns | are deleted, in moto's queue too |
| raises, or runs longer than `timeout` | all go back; `ApproximateReceiveCount` is one higher the next time |
| returns `batchItemFailures` | the listed ones go back. An unknown or empty id, a wrong shape, or an answer that is not JSON sends all back |
| calls `DeleteMessage` itself | that one is gone, also when the handler fails later |
| calls `ChangeMessageVisibility` itself | if it goes back, it is visible again after so many seconds of the clock |
| keeps failing, no `dead_letter` | the test fails after 10 receives (or `max_receive_count`) and shows each error |

A function error is the poller's business: it does not fail the test by itself. All of this holds with every
`story.delivery`. With `"twice"`, a batch the handler has handled arrives once more: "Lambda event source mappings
process each event at least once" ([AWS](https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html)). With `"manual"`,
the `Result` of `story.deliver` holds the function's error; you may look at it, but need not.

Four mistakes this finds: a handler that reads only `Records[0]`, one that returns the ids of the successes, one that
charges twice when a message comes back, and one that ignores the remaining time
([test](../tests/test_poller_planted_handlers.py)).

**FIFO queues** (a name that ends in `.fifo`):

- A message that failed holds back the later ones of its `MessageGroupId`; other groups go on.
- A message with a `MessageDeduplicationId` seen in the last five minutes of the clock is accepted and not delivered. A
  message sent without one gets the SHA-256 of its body, as with `ContentBasedDeduplication`.
- Records carry `SequenceNumber`, rising, and `MessageDeduplicationId`. The number is mockkit's, not the one in the
  answer of `SendMessage` (moto's are random).
- With `report_batch_item_failures`, return the first failed message **and all later ones** of its group
  ([AWS](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html)). A handler that leaves one out
  fails the test, because the order is lost.
- `DelaySeconds` on a message is refused, as on AWS.

Checked on AWS (20 Dec 2026, a standard queue with a dead-letter queue at `maxReceiveCount` 3 and a Python function): a
`batchItemFailures` answer returned only the listed message (receive counts 2, then 3, then the dead-letter queue); an
unknown `itemIdentifier` returned every message of the batch. AWS built batches with parallel pollers, so which messages
share a batch varies; the simulator batches in order. The other rules here come from AWS's documentation.

### The context and the environment

A poller's handler gets a context object: `aws_request_id`, `function_name`, `function_version`,
`invoked_function_arn`, `memory_limit_in_mb` (text, `"128"`), `log_group_name`, `log_stream_name`,
`client_context` (`None`), `identity` and `get_remaining_time_in_millis()`. While it runs, `AWS_REGION`,
`AWS_DEFAULT_REGION` and the `AWS_LAMBDA_*` variables for the name, version, memory size, initialization type and logs
are set ([AWS](https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html)).

The remaining time follows `mockkit.clock`: a fake service that takes four seconds calls
`mockkit.clock.advance(seconds=4)`.
When you give `timeout=`, real seconds count too, so a handler that really sleeps past it has failed. mockkit does not
stop the handler; it runs to its end and then counts as timed out.

## Functions called asynchronously

SNS, EventBridge, S3, schedules and `Invoke` with `Event` do not wait for the function, and Lambda itself tries again.

| Option | Default here | On AWS |
|---|---|---|
| `retries=2` | 0: the first error fails the test | 2: "by default Lambda attempts to run it two more times" |
| `retry_waits=True` | the tries follow at once | one minute, then two minutes. With this option they pass on `mockkit.clock` |
| `dead_letter="failed"` | none | A queue that gets the event as it is, with `RequestID`, `ErrorCode` and `ErrorMessage` as attributes |
| `on_failure="failures"` | none | A queue that gets the invocation record: the event, the error, the number of tries |
| `timeout=`, `function_name=` | no context | The handler gets the context and environment above; a timeout is a failed try |

```python
story.on("sns:orders", "Ann is mailed", mail_handler, retries=2, retry_waits=True, on_failure="mail-failures")
story.when("Ann orders", place_order, "kettle", 2, ANN)  # the first try fails
mockkit.clock.advance(minutes=1)  # the second
mockkit.clock.advance(minutes=2)  # the third; then the record goes to mail-failures
```

With a `dead_letter` or `on_failure` queue the error does not fail the test; `story.dead_letters("mail-failures")` gives
the bodies. Rules: [retries](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html),
[destinations](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-retain-records.html).

Jobs that finish later (Step Functions executions, Textract jobs): `mockkit.jobs.execution(("RUNNING", "SUCCEEDED"))`
and `mockkit.jobs.textract_job("analysis", ("IN_PROGRESS", "SUCCEEDED"), blocks=[...])` return stubs that answer the
statuses in order (the last one repeats), with the output, the error and cause, or the Textract blocks in pages of 1,000.

## Time

`mockkit.clock` is the clock of the test. It starts at 1 January 1970 and stands still until you move it.

| Call | Does |
|---|---|
| `mockkit.clock.advance(minutes=15)` | Moves it forward; messages whose time has come are delivered |
| `mockkit.clock.set(datetime(2026, 12, 20, tzinfo=timezone.utc))` | Puts it at a time |
| `with mockkit.clock.frozen():` | The code under test sees the same time in `datetime.now()` and `time.time()` |

These read it: the times in events, `DelaySeconds`, `visibility_timeout`, `retry_waits`, the five minutes of FIFO
deduplication, and the remaining time of a function. A delay comes from the message, or else from the queue: its
`DelaySeconds` attribute in moto, or `story.on(..., delay_seconds=60)`.

`frozen()` needs [time-machine](https://pypi.org/project/time-machine/) or
[freezegun](https://pypi.org/project/freezegun/), which you install yourself. Tried with time-machine 3.6 and freezegun 1.5.

```python
story.on("reminders", "Ann is reminded", remind_handler)
story.when("Ann orders", place_order, "kettle", 2, ANN)  # sends with DelaySeconds=900
with mockkit.clock.frozen():
    mockkit.clock.advance(minutes=15)  # remind_handler runs, and sees 15 minutes later
```

Until you call `set()`, the code under test sees 1 January 1970 there (one microsecond past midnight, because programs take
time 0 for "never"). Code that checks a certificate, a token or a date field needs a real date: call `mockkit.clock.set(...)`
first.

A test that ends before a delayed message is visible fails and says how far to move the clock.

## When a link breaks

The step that failed is shown with the step that sent its message:

```text
✅ When Ann orders 2 kettles
💥 When the warehouse packs the order  — KeyError: 'total_cents'
   after: Ann orders 2 kettles
   (the test stopped here)
```

On Python 3.11 and later the error also shows the message itself. The test also fails when:

- a handler never got a message (`no message from 'sqs:ship' reached: the order is shipped`);
- a message was left behind (`a message from 'sqs:ship' was never delivered`, with `"manual"`, or because the clock
  never reached its time);
- one chain of messages reached the same handler more than 50 times, because the flow keeps sending itself messages. Many
  messages, or many retries, are no such chain.

The [living document](stories.md) shows the links too: **When** the order is shipped *(after: the warehouse packs the
order)*.

## Remember what earlier steps saved

The second step reads what the first one saved. Choose one way per test:

| | moto | mockkit's own stubs |
|---|---|---|
| Install | `mockkit[moto]` | nothing |
| You write | tables and their first items | one stub per call |
| Reads and writes | answered by moto, an imitation of AWS | exactly what your stubs say |
| Works out `UpdateExpression` and conditions | yes | no, you write the result |
| Several orders in one test | yes | no, one value per name |
| Fails on a changed request | only if the result changes | yes |

### moto

```python
@pytest.mark.mockkit(moto=["dynamodb", "sqs"])
```

For the services you name, moto answers every call no stub matches. Every other service stays strict: a call without a
stub fails. Stubs still come first, so a stub with `"times": 1` can throttle one read before moto answers.

> [!WARNING]
> Use stubs for errors in front of moto. A stub that answers a *successful* write hides that write from moto, and later
> reads will not see it.

| Helper | Creates | Returns |
|---|---|---|
| `mockkit.table(name, *items, key="pk", sort=None, stream=False, gsi=None, lsi=None, ttl=None)` | DynamoDB table with these items. Indexes: `gsi={"by-status": {"key": "status", "sort": "created"}}`, `lsi={"by-date": {"sort": "created"}}`, with all attributes. `ttl` names an attribute | boto3 `Table` |
| `mockkit.queue(name, visibility_timeout=None, delay_seconds=None, dead_letter=None, max_receive_count=None, content_based_deduplication=False)` | SQS queue; its dead-letter queue is made too if it is not there | its URL |
| `mockkit.bucket(name)` | S3 bucket | its name |
| `mockkit.topic(name)` | SNS topic | its ARN |
| `mockkit.stream(name, shards=1)` | Kinesis stream | its name |
| `mockkit.subscription`, `.rule`, `.notification` | what connects them | see [routing](#routing-subscriptions-rules-and-notifications) |

Name the service in `moto=[...]` first. Set `AWS_DEFAULT_REGION` to the region your code uses, or pass `region=`.

### HTTP services

Point your code at the local server, `mockkit.url`, as in [conftest.py](../examples/flows/conftest.py), and give it a
stub file, here `mocks/carrier/label_L77.json`. `mockkit.http.calls` lists the requests that arrived.

```json
{"http": [{"method": "POST", "path": "/v1/labels", "match": {"json": {"weight_g": 1500}},
           "status": 201, "json": {"label_id": "L-77"}, "times": 1}]}
```

### Own stubs

A stub can remember parts of a request, and later stubs can use them:

```json
{
  "aws": [
    {
      "service": "dynamodb", "operation": "PutItem", "plain": true,
      "match": {"Item": {"pk": {"$regex": "^(?P<order_pk>ORDER#(?P<order_id>o-[0-9a-f]+))$"}}},
      "remember": {"order": "Item"},
      "response": {}
    },
    {
      "service": "dynamodb", "operation": "GetItem", "plain": true,
      "match": {"Key": {"pk": "${order_pk}"}},
      "response": {"Item": "${order}"}
    },
    {
      "service": "sqs", "operation": "SendMessage",
      "match": {"MessageBody": {"$json": {"order_id": "${order_id}"}}},
      "response": {"MessageId": "m-1"}
    }
  ]
}
```

| Write | Meaning |
|---|---|
| `"(?P<order_id>...)"` in a `$regex` | Remember the text this part matched |
| `"remember": {"order": "Item"}` | Remember a part of the request by its path (`Item.pk`, `json.id`, `MessageBody.id`) |
| `"${order_id}"` | Use it in a later `match` or response, alone or inside text |
| `{"$from": "order", "status": "SHIPPED"}` | Use a remembered object with some keys changed |
| `"/orders/${order_id}"` | Use it in the `path` of an HTTP stub |
| `{"$json": {...}}` | Match text that holds JSON, so a new field does not break the test |

`"plain": true` writes DynamoDB values as plain JSON. A stub answers any number of calls unless it has `times`. When a
`remember` runs again, the latest value stays; a named group that would change is an error. `remember` reads JSON text
on its way, such as an SQS `MessageBody` or an SNS `Message`.

This works between AWS and HTTP stubs in both directions. Using a name before a call has set it fails:
`needs ${order_id}, which no earlier call has set`. Text such as `"${price}"` stays text when no stub remembers that
name. Example: [examples/flows](../examples/flows).

## Limits

- Without the options of [a poller](#an-sqs-poller-batches-retries-dead-letter-queue) each message is handled alone, and
  a handler's error fails the test, except with `"manual"`, where a Then can check it. AWS would try again.
- A poller hands over what is waiting; there is no batching window, and only one batch is handled at a time.
- With stubs an event is built from the call your code made; [routing](#routing-subscriptions-rules-and-notifications)
  needs moto. The size of a copied object or an upload in parts is 0 then: the calls do not say it.
- moto sends the events of a rule to queues, buses and log groups; of the others, mockkit adds functions only. A rule with an
  SNS topic as target still fails in moto.
- `dead_letter` and `on_failure` take an SQS queue, not a topic, bucket, bus or function.
- `at_once` is one possible timing. It does not prove the code works for every timing.
- `at_once` cannot show a handler that runs while the sender is still working in another thread.
- A web request still running when the test ends is not waited for, so an error in it can go unseen.
- Async clients cannot use moto here.
- moto is an imitation of AWS, and stubs are what you wrote. Keep some tests against real services.
