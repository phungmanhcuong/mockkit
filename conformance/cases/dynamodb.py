from ..framework import case

DOCS = "https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BatchWriteItem.html"


@case(rule="dynamodb.batch-write.max-25", needs=("table",), source=DOCS)
def batch_write_26(target, observe, table):
    ddb = target.client("dynamodb")

    def write(n):
        items = [{"PutRequest": {"Item": {"pk": {"S": f"k{i}"}}}} for i in range(n)]
        return lambda: ddb.batch_write_item(RequestItems={table: items})

    observe.call("write_25", write(25))
    observe.call("write_26", write(26))
