from ..framework import case

DOCS = "https://docs.aws.amazon.com/AmazonS3/latest/API/"


@case(rule="s3.multipart.part-too-small", needs=("bucket",), source=DOCS + "API_CompleteMultipartUpload.html")
def multipart_part_too_small(target, observe, bucket):
    s3 = target.client("s3")
    upload = s3.create_multipart_upload(Bucket=bucket, Key="big")["UploadId"]
    parts = []
    for n in (1, 2):
        etag = s3.upload_part(Bucket=bucket, Key="big", UploadId=upload, PartNumber=n, Body=b"x" * 1024)["ETag"]
        parts.append({"ETag": etag, "PartNumber": n})
    observe.call(
        "complete",
        lambda: s3.complete_multipart_upload(
            Bucket=bucket, Key="big", UploadId=upload, MultipartUpload={"Parts": parts}
        ),
    )


@case(rule="s3.list-objects.truncated", needs=("bucket",), source=DOCS + "API_ListObjectsV2.html")
def list_objects_truncated(target, observe, bucket):
    s3 = target.client("s3")
    for k in ("a", "b", "c"):
        s3.put_object(Bucket=bucket, Key=k, Body=b"1")
    first = s3.list_objects_v2(Bucket=bucket, MaxKeys=2)
    observe.value(
        "first",
        {
            "key_count": first["KeyCount"],
            "truncated": first["IsTruncated"],
            "has_token": "NextContinuationToken" in first,
        },
    )
    rest = s3.list_objects_v2(Bucket=bucket, MaxKeys=2, ContinuationToken=first["NextContinuationToken"])
    observe.value("second", {"keys": [o["Key"] for o in rest["Contents"]], "truncated": rest["IsTruncated"]})


@case(rule="s3.get-object.missing-key", needs=("bucket",), source=DOCS + "API_GetObject.html")
def get_missing_key(target, observe, bucket):
    s3 = target.client("s3")
    observe.call("get", lambda: s3.get_object(Bucket=bucket, Key="nope"))
    observe.call("head", lambda: s3.head_object(Bucket=bucket, Key="nope"))


@case(rule="s3.delete-object.missing-key-succeeds", needs=("bucket",), source=DOCS + "API_DeleteObject.html")
def delete_missing_key(target, observe, bucket):
    observe.call("delete", lambda: target.client("s3").delete_object(Bucket=bucket, Key="nope"))


EVENTS = "https://docs.aws.amazon.com/AmazonS3/latest/userguide/"


def _records(sqs, queue, wanted):
    """The S3 event records in a queue, the oldest first: long polling until `wanted` have come, then one more look.
    S3 also sends an s3:TestEvent, without `Records`, when the notification is set up."""
    import json

    out = []
    for _ in range(6):
        enough = len(out) >= wanted
        got = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10, WaitTimeSeconds=3 if enough else 10)
        for m in got.get("Messages", []):
            out += json.loads(m["Body"]).get("Records", [])
        if enough or not got.get("Messages"):
            break
    return sorted(out, key=lambda r: r["eventTime"])


@case(
    rule="s3.event.multipart-upload",
    needs=("bucket_queue",),
    source=EVENTS + "notification-how-to-event-types-and-destinations.html",
)
def multipart_upload_event(target, observe, bucket_queue):
    s3, bucket = target.client("s3"), bucket_queue.bucket
    upload = s3.create_multipart_upload(Bucket=bucket, Key="big")["UploadId"]
    parts = []
    for n, size in ((1, 5 * 1024 * 1024), (2, 1)):  # every part but the last is at least 5 MiB
        etag = s3.upload_part(Bucket=bucket, Key="big", UploadId=upload, PartNumber=n, Body=b"x" * size)["ETag"]
        parts.append({"ETag": etag, "PartNumber": n})
    s3.complete_multipart_upload(Bucket=bucket, Key="big", UploadId=upload, MultipartUpload={"Parts": parts})
    got = _records(target.client("sqs"), bucket_queue.queue, 1)
    observe.value("events", [r["eventName"] for r in got])
    observe.value("sizes", [r["s3"]["object"].get("size") for r in got])
    observe.value("etag_counts_the_parts", [r["s3"]["object"].get("eTag", "").endswith("-2") for r in got])


@case(
    rule="s3.event.copy",
    needs=("bucket_queue",),
    source=EVENTS + "notification-how-to-event-types-and-destinations.html",
)
def copy_event(target, observe, bucket_queue):
    s3, bucket = target.client("s3"), bucket_queue.bucket
    s3.put_object(Bucket=bucket, Key="from", Body=b"abc")
    s3.copy_object(Bucket=bucket, Key="to", CopySource={"Bucket": bucket, "Key": "from"})
    got = _records(target.client("sqs"), bucket_queue.queue, 2)
    observe.value("events", sorted([r["s3"]["object"]["key"], r["eventName"]] for r in got))


@case(
    rule="s3.event.delete",
    needs=("bucket_queue",),
    source=EVENTS + "notification-how-to-event-types-and-destinations.html",
)
def delete_event(target, observe, bucket_queue):
    s3, bucket = target.client("s3"), bucket_queue.bucket
    for key in ("a", "b", "c"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"1")
    s3.delete_object(Bucket=bucket, Key="a")
    s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": "b"}, {"Key": "c"}]})
    got = _records(target.client("sqs"), bucket_queue.queue, 6)
    removed = [r for r in got if r["eventName"].startswith("ObjectRemoved")]
    observe.value("removed", sorted([r["s3"]["object"]["key"], r["eventName"]] for r in removed))
    observe.value("object_keys", sorted({k for r in removed for k in r["s3"]["object"]}))


@case(
    rule="s3.event.key-encoding",
    needs=("bucket_queue",),
    source=EVENTS + "notification-content-structure.html",
)
def key_encoding_in_events(target, observe, bucket_queue):
    s3, bucket = target.client("s3"), bucket_queue.bucket
    keys = ("in/red flower.jpg", "in/a+b.txt", "in/report(1).pdf", "in/caf\u00e9.txt")
    for key in keys:
        s3.put_object(Bucket=bucket, Key=key, Body=b"1")
    got = _records(target.client("sqs"), bucket_queue.queue, len(keys))
    observe.value("keys_in_events", sorted(r["s3"]["object"]["key"] for r in got))
