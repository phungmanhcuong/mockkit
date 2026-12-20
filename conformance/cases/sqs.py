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
