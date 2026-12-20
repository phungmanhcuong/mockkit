from ..framework import case

DOCS = "https://docs.aws.amazon.com/sns/latest/api/API_PublishBatch.html"


@case(rule="sns.publish-batch.max-10", needs=("topic",), source=DOCS)
def publish_batch_11(target, observe, topic):
    sns = target.client("sns")

    def batch(n):
        entries = [{"Id": str(i), "Message": "x"} for i in range(n)]
        return lambda: sns.publish_batch(TopicArn=topic, PublishBatchRequestEntries=entries)

    observe.call("batch_of_10", batch(10))
    observe.call("batch_of_11", batch(11))


@case(
    rule="sns.publish.max-bytes", needs=("topic",), source="https://docs.aws.amazon.com/sns/latest/api/API_Publish.html"
)
def publish_over_256_kib(target, observe, topic):
    sns = target.client("sns")
    for name, size in (("at_limit", 262_144), ("one_over", 262_145)):
        observe.call(name, lambda size=size: sns.publish(TopicArn=topic, Message="x" * size))


def _bodies(sqs, queue, wait=10):
    """The bodies waiting in a queue (long polling, until nothing more comes)."""
    out = []
    for _ in range(3):
        got = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10, WaitTimeSeconds=wait).get("Messages", [])
        out += [m["Body"] for m in got]
        if not got:
            break
        wait = 2
    return out


@case(
    rule="sns.delivery.envelope-in-sqs-body",
    needs=("topic_queue",),
    source="https://docs.aws.amazon.com/sns/latest/dg/sns-large-payload-raw-message-delivery.html",
)
def envelope_in_sqs_body(target, observe, topic_queue):
    import json

    target.client("sns").publish(TopicArn=topic_queue.topic, Message="hello", Subject="s")
    bodies = _bodies(target.client("sqs"), topic_queue.queue)
    observe.value("messages", len(bodies))
    env = json.loads(bodies[0]) if bodies else {}
    observe.value(
        "envelope_keys",
        sorted(k for k in env if k in ("Type", "MessageId", "TopicArn", "Subject", "Message", "Timestamp")),
    )
    observe.value("type", env.get("Type"))
    observe.value("message", env.get("Message"))


@case(
    rule="sns.delivery.raw-message",
    needs=("topic_queue",),
    source="https://docs.aws.amazon.com/sns/latest/dg/sns-large-payload-raw-message-delivery.html",
)
def raw_message_delivery(target, observe, topic_queue):
    target.client("sns").set_subscription_attributes(
        SubscriptionArn=topic_queue.subscription, AttributeName="RawMessageDelivery", AttributeValue="true"
    )
    target.client("sns").publish(TopicArn=topic_queue.topic, Message="hello raw")
    bodies = _bodies(target.client("sqs"), topic_queue.queue)
    observe.value("bodies", bodies)


@case(
    rule="sns.filter-policy.drops-message",
    needs=("topic_queue",),
    source="https://docs.aws.amazon.com/sns/latest/dg/sns-subscription-filter-policies.html",
)
def filter_policy_drops(target, observe, topic_queue):
    import json

    sns = target.client("sns")
    sns.set_subscription_attributes(
        SubscriptionArn=topic_queue.subscription,
        AttributeName="FilterPolicy",
        AttributeValue=json.dumps({"kind": ["order"]}),
    )
    import time

    time.sleep(3)  # a new filter policy takes a moment to apply
    sns.publish(
        TopicArn=topic_queue.topic,
        Message="no-match",
        MessageAttributes={"kind": {"DataType": "String", "StringValue": "refund"}},
    )
    sns.publish(
        TopicArn=topic_queue.topic,
        Message="match",
        MessageAttributes={"kind": {"DataType": "String", "StringValue": "order"}},
    )
    bodies = _bodies(target.client("sqs"), topic_queue.queue)
    observe.value("delivered", sorted(json.loads(b)["Message"] for b in bodies))


@case(
    rule="sns.publish-batch.reaches-subscribers",
    needs=("topic_queue",),
    source="https://docs.aws.amazon.com/sns/latest/api/API_PublishBatch.html",
)
def publish_batch_reaches_subscribers(target, observe, topic_queue):
    import json

    sns = target.client("sns")
    out = sns.publish_batch(
        TopicArn=topic_queue.topic, PublishBatchRequestEntries=[{"Id": str(i), "Message": f"m{i}"} for i in range(3)]
    )
    observe.value("successful", len(out.get("Successful", [])))
    bodies = _bodies(target.client("sqs"), topic_queue.queue)
    observe.value("delivered", sorted(json.loads(b)["Message"] for b in bodies))
