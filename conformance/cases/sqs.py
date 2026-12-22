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


@case(
    rule="sqs.fifo.dedup-in-5-minutes",
    needs=("fifo_queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/FIFO-queues-exactly-once-processing.html",
)
def fifo_dedup(target, observe, fifo_queue):
    sqs = target.client("sqs")
    for _ in range(2):
        sqs.send_message(QueueUrl=fifo_queue, MessageBody="same", MessageGroupId="g", MessageDeduplicationId="d-1")
    got = []
    for _ in range(3):
        got += sqs.receive_message(QueueUrl=fifo_queue, MaxNumberOfMessages=10, WaitTimeSeconds=3).get("Messages", [])
    observe.value("received", len(got))


@case(
    rule="sqs.dead-letter.after-max-receive",
    needs=("dead_letter",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html",
)
def dead_letter_after_two_receives(target, observe, dead_letter):
    import time

    sqs = target.client("sqs")
    sqs.send_message(QueueUrl=dead_letter.queue, MessageBody="poison")
    counts = []
    for _ in range(3):
        got = sqs.receive_message(
            QueueUrl=dead_letter.queue, WaitTimeSeconds=3, AttributeNames=["ApproximateReceiveCount"]
        ).get("Messages", [])
        counts.append([m["Attributes"]["ApproximateReceiveCount"] for m in got])
        time.sleep(2)  # past the 1 s visibility timeout
    observe.value("main_receives", counts)
    in_dlq = sqs.receive_message(QueueUrl=dead_letter.topic, WaitTimeSeconds=5).get("Messages", [])
    observe.value("in_dead_letter_queue", [m["Body"] for m in in_dlq])


@case(
    rule="sqs.queue.missing",
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_GetQueueUrl.html",
)
def missing_queue(target, observe):
    sqs = target.client("sqs")
    observe.call("get_url", lambda: sqs.get_queue_url(QueueName="conf-does-not-exist"))


@case(
    rule="sqs.visibility.expired-handle",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ChangeMessageVisibility.html",
)
def expired_receipt_handle(target, observe, queue):
    import time

    sqs = target.client("sqs")
    sqs.send_message(QueueUrl=queue, MessageBody="x")
    handle = sqs.receive_message(QueueUrl=queue, VisibilityTimeout=1, WaitTimeSeconds=5)["Messages"][0]["ReceiptHandle"]
    time.sleep(2.5)  # the visibility timeout has passed: the message is no longer in flight
    observe.call(
        "change", lambda: sqs.change_message_visibility(QueueUrl=queue, ReceiptHandle=handle, VisibilityTimeout=30)
    )
    observe.call("delete", lambda: sqs.delete_message(QueueUrl=queue, ReceiptHandle=handle))


@case(
    rule="sqs.region.other-region-client",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-queue-url.html",
)
def queue_called_from_another_region(target, observe, queue):
    here, there = target.client("sqs"), target.client("sqs", region="us-west-2")
    observe.call("same_region", lambda: here.get_queue_attributes(QueueUrl=queue, AttributeNames=["All"]))
    observe.call("other_region", lambda: there.get_queue_attributes(QueueUrl=queue, AttributeNames=["All"]))
    observe.call("other_region_send", lambda: there.send_message(QueueUrl=queue, MessageBody="x"))


@case(
    rule="sqs.receipt-handle.of-an-earlier-receive",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_DeleteMessage.html",
)
def delete_with_the_handle_of_an_earlier_receive(target, observe, queue):
    import time

    sqs = target.client("sqs")
    sqs.send_message(QueueUrl=queue, MessageBody="x")
    handles = []
    for _ in range(2):
        got = sqs.receive_message(QueueUrl=queue, VisibilityTimeout=2, WaitTimeSeconds=5)["Messages"]
        handles.append(got[0]["ReceiptHandle"])
        time.sleep(3)  # past the visibility timeout
    observe.value("handles_differ", handles[0] != handles[1])
    observe.call("delete_with_the_old_handle", lambda: sqs.delete_message(QueueUrl=queue, ReceiptHandle=handles[0]))
    left = sqs.receive_message(QueueUrl=queue, WaitTimeSeconds=5).get("Messages", [])
    observe.value("message_still_there", len(left))


@case(
    rule="sqs.fifo.group-blocked-while-in-flight",
    needs=("fifo_queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html",
)
def fifo_group_blocked(target, observe, fifo_queue):
    sqs = target.client("sqs")

    def send(body, group):
        sqs.send_message(QueueUrl=fifo_queue, MessageBody=body, MessageGroupId=group, MessageDeduplicationId=body)

    def receive():
        got = sqs.receive_message(QueueUrl=fifo_queue, MaxNumberOfMessages=10, WaitTimeSeconds=3)
        return got.get("Messages", [])

    send("g1", "g")
    first = receive()
    send("g2", "g")
    send("h1", "h")
    observe.value("first", [m["Body"] for m in first])
    observe.value("while_g1_is_in_flight", [m["Body"] for m in receive()])
    sqs.delete_message(QueueUrl=fifo_queue, ReceiptHandle=first[0]["ReceiptHandle"])
    observe.value("after_g1_is_deleted", [m["Body"] for m in receive()])


@case(
    rule="sqs.delay.hides-message",
    needs=("queue",),
    source="https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-message-timers.html",
)
def delayed_message_is_hidden(target, observe, queue):
    import time

    sqs = target.client("sqs")
    sqs.send_message(QueueUrl=queue, MessageBody="later", DelaySeconds=5)
    observe.value("at_once", len(sqs.receive_message(QueueUrl=queue).get("Messages", [])))
    time.sleep(6)
    late = sqs.receive_message(QueueUrl=queue, WaitTimeSeconds=5).get("Messages", [])
    observe.value("after_the_delay", [m["Body"] for m in late])
