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
