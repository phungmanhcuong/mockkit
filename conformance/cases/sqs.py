from ..framework import case

DOCS = "https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/quotas-messages.html"


@case(rule="sqs.batch.max-entries", needs=("queue",), source=DOCS)
def batch_of_11(target, observe, queue):
    sqs = target.client("sqs")

    def batch(n):
        entries = [{"Id": str(i), "MessageBody": "x"} for i in range(n)]
        return lambda: sqs.send_message_batch(QueueUrl=queue, Entries=entries)

    observe.call("batch_of_10", batch(10))
    observe.call("batch_of_11", batch(11))


@case(rule="sqs.message.max-bytes", needs=("queue",), source=DOCS)
def message_over_1_mib(target, observe, queue):
    sqs = target.client("sqs")
    for name, size in (("at_limit", 1_048_576), ("one_over", 1_048_577)):
        observe.call(name, lambda size=size: sqs.send_message(QueueUrl=queue, MessageBody="x" * size))


@case(
    rule="sqs.receive.max-number",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ReceiveMessage.html",
)
def receive_11(target, observe, queue):
    sqs = target.client("sqs")
    observe.call("receive_10", lambda: sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10))
    observe.call("receive_11", lambda: sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=11))


@case(
    rule="sqs.delay.max-900",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html",
)
def delay_901(target, observe, queue):
    sqs = target.client("sqs")
    observe.call("delay_900", lambda: sqs.send_message(QueueUrl=queue, MessageBody="x", DelaySeconds=900))
    observe.call("delay_901", lambda: sqs.send_message(QueueUrl=queue, MessageBody="x", DelaySeconds=901))


@case(
    rule="sqs.receive.wait-max-20",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ReceiveMessage.html",
)
def wait_21(target, observe, queue):
    sqs = target.client("sqs")
    observe.call("wait_21", lambda: sqs.receive_message(QueueUrl=queue, WaitTimeSeconds=21))


@case(
    rule="sqs.visibility.message-returns",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html",
)
def message_returns_after_visibility_timeout(target, observe, queue):
    import time

    sqs = target.client("sqs")
    sqs.send_message(QueueUrl=queue, MessageBody="v")
    first = sqs.receive_message(QueueUrl=queue, VisibilityTimeout=1, WaitTimeSeconds=5)
    observe.value("first_receive", len(first.get("Messages", [])))
    observe.value("second_receive_at_once", len(sqs.receive_message(QueueUrl=queue).get("Messages", [])))
    time.sleep(2.5)
    again = sqs.receive_message(QueueUrl=queue, WaitTimeSeconds=5, AttributeNames=["ApproximateReceiveCount"])
    observe.value("after_timeout", len(again.get("Messages", [])))
    observe.value(
        "receive_count",
        again["Messages"][0]["Attributes"].get("ApproximateReceiveCount") if again.get("Messages") else None,
    )


@case(
    rule="sqs.batch.partial-failure",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_DeleteMessageBatch.html",
)
def delete_batch_with_bad_entry(target, observe, queue):
    sqs = target.client("sqs")
    out = sqs.delete_message_batch(QueueUrl=queue, Entries=[{"Id": "a", "ReceiptHandle": "not-a-real-handle"}])
    observe.value("successful", len(out.get("Successful", [])))
    observe.value("failed_codes", [f.get("Code") for f in out.get("Failed", [])])
    observe.value("sender_fault", [f.get("SenderFault") for f in out.get("Failed", [])])
