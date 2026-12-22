"""One call per row of data/limits.json that is not in tests/test_limits.py itself: `(service, "Operation#what")` ->
(limit, call), where `call(limit)` is allowed on AWS and `call(limit + 1)` is one unit over. tests/test_limits.py runs
them against stubs, tests/test_limits_table.py also against moto. A row without a call fails both."""

import boto3

R = "us-east-1"
Q = f"https://sqs.{R}.amazonaws.com/123456789012/q"
T = f"arn:aws:sns:{R}:123456789012:t"
KB400 = 400 * 1024
UPLOAD = ["u"]  # the id of an open upload; with moto a real one


def c(service):
    return boto3.client(service, region_name=R)


def item(i, size=None):
    """{"pk": "007", "v": "xxx"}, `size` bytes as DynamoDB counts them (names and values)."""
    out = {"pk": {"S": f"{i:03}"}}
    return {**out, "v": {"S": "x" * (size - 6)}} if size else out


def put(i, size=None):
    return {"PutRequest": {"Item": item(i, size)}}


def write_two_tables(n):
    puts = [put(i) for i in range(n)]
    c("dynamodb").batch_write_item(RequestItems={"t": puts[:13], "u": puts[13:]})


def get_two_tables(n):
    keys = [item(i) for i in range(n)]
    c("dynamodb").batch_get_item(RequestItems={"t": {"Keys": keys[:60]}, "u": {"Keys": keys[60:]}})


def update(n):
    c("dynamodb").update_item(  # pk + 003 = 5, v = 1, the value
        TableName="t",
        Key=item(3),
        UpdateExpression="SET #v = :v REMOVE old",
        ExpressionAttributeNames={"#v": "v"},
        ExpressionAttributeValues={":v": {"S": "x" * (n - 6)}},
    )


def transact(items):
    c("dynamodb").transact_write_items(TransactItems=[{"Put": {"TableName": "t", "Item": i}} for i in items])


def transact_bytes(n):
    transact([item(i, 400_000) for i in range(10)] + [item(10, n - 4_000_000)])


def sqs_entry(i, **more):
    return {"Id": str(i), "MessageBody": "x", **more}


def sqs_handles(operation, ids):
    more = {"VisibilityTimeout": 1} if "visibility" in operation else {}
    getattr(c("sqs"), operation)(QueueUrl=Q, Entries=[{"Id": i, "ReceiptHandle": "h", **more} for i in ids])


def send_batch(entries):
    return c("sqs").send_message_batch(QueueUrl=Q, Entries=entries)


def publish_batch(entries):
    c("sns").publish_batch(TopicArn=T, PublishBatchRequestEntries=entries)


ATTRIBUTE = {"a": {"DataType": "String", "StringValue": "xyz"}}  # 1 + 6 + 3 = 10 bytes


def put_events(n):
    entry = {"Source": "s", "DetailType": "d", "Resources": ["r"], "Time": 0}  # 3 bytes, and 14 for the time
    detail = '{"a":"' + "x" * (n - 17 - 100 - 8) + '"}'
    c("events").put_events(
        Entries=[{**entry, "Detail": detail}, {"Source": "s", "DetailType": "d" * 97, "Detail": "{}"}]
    )


def invoke(kind):
    more = {"InvocationType": kind} if kind else {}
    return lambda n: c("lambda").invoke(FunctionName="f", Payload=b'"' + b"x" * (n - 2) + b'"', **more)


def complete(n):
    parts = [{"PartNumber": i + 1, "ETag": "e"} for i in range(n)]
    c("s3").complete_multipart_upload(Bucket="bucket", Key="k", UploadId=UPLOAD[0], MultipartUpload={"Parts": parts})


def records(n, data=b"x"):
    c("kinesis").put_records(StreamName="s", Records=[{"Data": data, "PartitionKey": "p"} for _ in range(n)])


def record_bytes(n):
    half = n // 2
    recs = [{"Data": b"x" * (size - 1), "PartitionKey": "p"} for size in (half, n - half)]
    c("kinesis").put_records(StreamName="s", Records=recs)


def document(operation, pages=False):
    def call(n):
        doc = {"Bytes": b"x" * n}
        more = {"FeatureTypes": ["FORMS"]} if operation == "analyze_document" else {}
        getattr(c("textract"), operation)(**({"DocumentPages": [doc]} if pages else {"Document": doc}), **more)

    return call


MIB = 1024 * 1024
CALLS = {
    ("dynamodb", "BatchWriteItem#total"): (25, write_two_tables),
    ("dynamodb", "BatchWriteItem#copies"): (
        1,
        lambda n: c("dynamodb").batch_write_item(RequestItems={"t": [put(1)] * n + [put(2)]}),
    ),
    ("dynamodb", "BatchWriteItem#item"): (
        KB400,
        lambda n: c("dynamodb").batch_write_item(RequestItems={"t": [put(1), put(2, n)]}),
    ),
    ("dynamodb", "BatchGetItem#total"): (100, get_two_tables),
    ("dynamodb", "BatchGetItem#copies"): (
        1,
        lambda n: c("dynamodb").batch_get_item(RequestItems={"t": {"Keys": [item(1)] * n + [item(2)]}}),
    ),
    ("dynamodb", "PutItem"): (KB400, lambda n: c("dynamodb").put_item(TableName="t", Item=item(1, n))),
    ("dynamodb", "PutItem#sets"): (
        0,
        lambda n: c("dynamodb").put_item(TableName="t", Item={**item(1), "tags": {"SS": ["a"] * (1 - n)}}),
    ),
    ("dynamodb", "UpdateItem"): (KB400, update),
    ("dynamodb", "TransactWriteItems#copies"): (1, lambda n: transact([item(1)] * n + [item(2)])),
    ("dynamodb", "TransactWriteItems#bytes"): (4 * MIB, transact_bytes),
    ("dynamodb", "BatchExecuteStatement"): (
        25,
        lambda n: c("dynamodb").batch_execute_statement(
            Statements=[{"Statement": f"SELECT * FROM t WHERE pk = '{i:03}'"} for i in range(n)]
        ),
    ),
    ("sqs", "SendMessageBatch#bytes"): (
        MIB,
        lambda n: send_batch([sqs_entry(1, MessageBody="x" * (n - 11), MessageAttributes=ATTRIBUTE), sqs_entry(2)]),
    ),
    ("sqs", "SendMessageBatch#empty"): (0, lambda n: send_batch([sqs_entry(1)] * (1 - n))),
    ("sqs", "SendMessageBatch#copies"): (1, lambda n: send_batch([sqs_entry(1)] * n + [sqs_entry(2)])),
    ("sqs", "DeleteMessageBatch#empty"): (0, lambda n: sqs_handles("delete_message_batch", ["1"] * (1 - n))),
    ("sqs", "DeleteMessageBatch#copies"): (1, lambda n: sqs_handles("delete_message_batch", ["1"] * n)),
    ("sqs", "ChangeMessageVisibilityBatch#empty"): (
        0,
        lambda n: sqs_handles("change_message_visibility_batch", ["1"] * (1 - n)),
    ),
    ("sqs", "ChangeMessageVisibilityBatch#copies"): (
        1,
        lambda n: sqs_handles("change_message_visibility_batch", ["1"] * n),
    ),
    ("sqs", "SendMessage#attributes"): (
        100,
        lambda n: c("sqs").send_message(
            QueueUrl=Q, MessageBody="x", MessageAttributes={f"a{i}": ATTRIBUTE["a"] for i in range(n)}
        ),
    ),
    ("sqs", "SendMessage#fifo"): (
        0,
        lambda n: c("sqs").send_message(
            QueueUrl=f"{Q}.fifo", MessageBody="x", MessageGroupId="g", MessageDeduplicationId=str(n), DelaySeconds=n
        ),
    ),
    ("sns", "PublishBatch#bytes"): (
        256 * 1024,
        lambda n: publish_batch(
            [{"Id": "1", "Message": "x" * (n - 11), "MessageAttributes": ATTRIBUTE}, {"Id": "2", "Message": "x"}]
        ),
    ),
    ("sns", "PublishBatch#empty"): (0, lambda n: publish_batch([{"Id": "1", "Message": "x"}] * (1 - n))),
    ("sns", "PublishBatch#copies"): (1, lambda n: publish_batch([{"Id": "1", "Message": "x"}] * n)),
    ("events", "PutEvents#bytes"): (MIB, put_events),
    ("lambda", "Invoke#sync"): (6 * MIB, invoke(None)),
    ("lambda", "Invoke#event"): (MIB, invoke("Event")),
    ("s3", "DeleteObjects"): (
        1000,
        lambda n: c("s3").delete_objects(Bucket="bucket", Delete={"Objects": [{"Key": str(i)} for i in range(n)]}),
    ),
    ("s3", "UploadPart"): (
        10000,
        lambda n: c("s3").upload_part(Bucket="bucket", Key="k", UploadId=UPLOAD[0], PartNumber=n),
    ),
    ("s3", "UploadPartCopy"): (
        10000,
        lambda n: c("s3").upload_part_copy(
            Bucket="bucket", Key="k", UploadId=UPLOAD[0], PartNumber=n, CopySource="bucket/k"
        ),
    ),
    ("s3", "CompleteMultipartUpload"): (10000, complete),
    ("kinesis", "PutRecords"): (500, records),
    ("kinesis", "PutRecords#bytes"): (10 * MIB, record_bytes),
    ("textract", "DetectDocumentText"): (10 * MIB, document("detect_document_text")),
    ("textract", "AnalyzeDocument"): (10 * MIB, document("analyze_document")),
    ("textract", "AnalyzeExpense"): (10 * MIB, document("analyze_expense")),
    ("textract", "AnalyzeID"): (10 * MIB, document("analyze_id", pages=True)),
}

# rows that do not refuse the call: an entry that fails alone, a number AWS lowers (tests/test_limits_table.py)
OTHER = {
    ("sqs", "SendMessageBatch"),
    ("events", "PutEvents"),
    ("s3", "ListObjectsV2"),
    ("s3", "ListObjects"),
    ("s3", "ListObjectVersions"),
    ("s3", "ListParts"),
    ("s3", "ListMultipartUploads"),
}
