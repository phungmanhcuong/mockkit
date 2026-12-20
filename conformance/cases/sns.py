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
