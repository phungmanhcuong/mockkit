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
- [When messages arrive](#when-messages-arrive)
- [When a link breaks](#when-a-link-breaks)
- [Remember what earlier steps saved](#remember-what-earlier-steps-saved)
- [Limits](#limits)

## An SQS poller: batches, retries, dead-letter queue

Give `story.on` any of `batch_size`, `report_batch_item_failures`, `max_receive_count`, `dead_letter`, `timeout`,
`function_name` for an SQS queue and the consumer behaves as AWS's event source mapping, not as "one call per message":

| Behaviour | How it shows in a test |
|---|---|
| Up to `batch_size` (default 10) waiting messages arrive in one event with several `Records` | `len(event["Records"])` |
| The handler returns: the batch is deleted | no second call |
| The handler raises, or runs longer than `timeout` seconds of `kit.clock` (default 3): the whole batch returns | the next call has `ApproximateReceiveCount` plus one |
| `report_batch_item_failures=True`: the handler's `{"batchItemFailures": [{"itemIdentifier": id}]}` returns only those; an unknown or empty id, or a wrong shape, returns all | the next call carries only the failed ones |
| After `max_receive_count` receives the message moves to `dead_letter` | `story.dead_letters("orders-dlq")`; `story.on("orders-dlq", ...)` handles it |
| No dead-letter queue and the message keeps failing | the test fails after 10 receives with the history of each |
| The handler gets `aws_request_id`, `function_name`, `invoked_function_arn`, `memory_limit_in_mb`, `get_remaining_time_in_millis()` (driven by `kit.clock`), and `AWS_LAMBDA_FUNCTION_NAME`, `AWS_REGION` are set while it runs | read them in the handler |

Checked on AWS (20 Dec 2026, queue with a dead-letter queue at `maxReceiveCount` 3 and a Python function, notes in
`conformance-notes/4.2-poller-on-aws.json` of the work folder): a `batchItemFailures` answer returned only the listed
message (receive counts 2, then 3, then the dead-letter queue); an unknown `itemIdentifier` returned every message of
the batch. AWS built batches with parallel pollers, so which messages share a batch varies; the simulator batches in
order. Not observed: the retry of a function that raises (the run ended first).

For SNS, EventBridge and S3 consumers `story.on(source, text, handler, retries=2)` calls a failing function up to
three times in all, as AWS does for an asynchronous invocation; the error counts once the tries are used up.

Jobs that finish later (Step Functions executions, Textract jobs): `mockkit.jobs.execution(("RUNNING", "SUCCEEDED"))`
and `mockkit.jobs.textract_job("analysis", ("IN_PROGRESS", "SUCCEEDED"), blocks=[...])` return stubs that answer the
statuses in order (the last one repeats), with the output, the error and cause, or the Textract blocks in pages of 1,000.

A message that goes back is delivered again at once; the visibility timeout is not simulated. FIFO queues (a failed
message blocking its group) and asynchronous retries (SNS, EventBridge, S3: up to three tries) are not done.

## Connect the steps

`story.on(source, text, handler)` says which function handles the messages from a source. Call it before the `when`.

| Source | The handler gets a message when the code calls | Example |
|---|---|---|
| `"pack"` or `"sqs:pack"` | SQS `SendMessage`, `SendMessageBatch` | queue named `pack` |
| `"sns:orders"` | SNS `Publish` | topic named `orders` |
| `"events:default/OrderPlaced"` | EventBridge `PutEvents` | one detail type; `"events:default"` takes all |
| `"s3:invoices/in/"` | S3 `PutObject` | keys that start with `in/`; `"s3:invoices"` takes all |
| `"dynamodb:orders"`, `"kinesis:clicks"` | A DynamoDB write (moto), Kinesis `PutRecord(s)` | [streams](event-sources.md#streams) |
| `"schedule:nightly"` | nothing: the test calls `story.tick("nightly")` | [schedules](event-sources.md#schedules) |

HTTP requests, and the options of streams, are in [Requests, streams and schedules](event-sources.md).

The handler is called as Lambda calls it: `handler(event, None)`. The event has the fields and types of the sample
events AWS publishes with SAM CLI; a test compares them. A message the service refused (an error, or a failed entry of
a batch) is not delivered. A queue has one handler; a topic, bus or bucket can have several.

## When messages arrive

Real queues give no promise about timing, so a flow should work with each of these:

| `story.delivery =` | What happens | Finds |
|---|---|---|
| `"after"` (default) | The step ends, then its messages are handled | Wrong or missing data between steps |
| `"at_once"` | Each message is handled before the sending code goes on | A message sent **before** the data it needs is saved |
| `"twice"` | Like `after`, and each message arrives two times | A customer charged or mailed twice |
| `"manual"` | Nothing is handled until `story.deliver("pack")` | What happens **between** two steps, e.g. a cancelled order |

Run one test with several timings through `@pytest.mark.parametrize`, as above. On 15 planted bugs, `after` caught 13
(moto) and 14 (own stubs); `at_once` caught all 15 with both.

With `"manual"`, `story.deliver(source, times=1)` takes the one waiting message from that source and hands it over
`times` times. It returns the last `Result`, so a Then can check an expected error; the message does not wait again.
`source` is the text you gave to `story.on`. To test a retry, use `times=2`; only the last result is checked.

```python
story.delivery = "manual"
story.on("pack", "the warehouse packs the order", pack_handler)
story.when("Ann orders 2 kettles", place_order, "kettle", 2, ANN)
packing = story.deliver("pack")
with story.then("packing is refused"):
    assert packing.raised(OrderCancelled)
```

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
- a message was left behind (`a message from 'sqs:ship' was never delivered`, with `"manual"`);
- more than 50 messages were delivered, because the flow keeps sending itself messages.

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
| `mockkit.table(name, *items, key="pk", sort=None, stream=False)` | DynamoDB table with these items | boto3 `Table` |
| `mockkit.queue(name)` | SQS queue | its URL |
| `mockkit.bucket(name)` | S3 bucket | its name |
| `mockkit.topic(name)` | SNS topic | its ARN |
| `mockkit.stream(name, shards=1)` | Kinesis stream | its name |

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

- Each message is handled alone: no batches, no partial batch failures, no dead-letter queue.
- A handler's error fails the test, except with `"manual"`, where a Then can check it. AWS would try again.
- `at_once` is one possible timing. It does not prove the code works for every timing.
- `at_once` cannot show a handler that runs while the sender is still working in another thread.
- A web request still running when the test ends is not waited for, so an error in it can go unseen.
- Async clients cannot use moto here.
- moto is an imitation of AWS, and stubs are what you wrote. Keep some tests against real services.
