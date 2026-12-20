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
