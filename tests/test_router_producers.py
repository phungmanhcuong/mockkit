"""Roadmap 4.3, gap C3: calls that sent nothing to a handler until now. Which call sends which S3 event:
https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-event-types-and-destinations.html"""

import io

import pytest
from router_helper import R, Routes, arn

MB = 1024 * 1024
TOPIC = arn("sns", "orders")
STUBS = [
    {"service": "s3", "operation": "CopyObject", "response": {"CopyObjectResult": {"ETag": '"e"'}, "VersionId": "v2"}},
    {"service": "s3", "operation": "CreateMultipartUpload", "response": {"UploadId": "u"}},
    {"service": "s3", "operation": "UploadPart", "response": {"ETag": '"p1"'}},
    {"service": "s3", "operation": "UploadPartCopy", "response": {"CopyPartResult": {"ETag": '"p2"'}}},
    {"service": "s3", "operation": "CompleteMultipartUpload", "response": {"ETag": '"e-1"'}},
]


def names(f):
    return [e["Records"][0]["eventName"] for e in f.events]


def objects(f):
    return [e["Records"][0]["s3"]["object"] for e in f.events]


def in_parts(s3):
    """An upload in two parts, the second one with UploadPartCopy."""
    up = s3.create_multipart_upload(Bucket="files", Key="big")["UploadId"]
    first = s3.upload_part(Bucket="files", Key="big", UploadId=up, PartNumber=1, Body=b"x" * 5 * MB)["ETag"]
    source = {"Bucket": "files", "Key": "small"}
    copied = s3.upload_part_copy(Bucket="files", Key="big", UploadId=up, PartNumber=2, CopySource=source)
    parts = [{"ETag": first, "PartNumber": 1}, {"ETag": copied["CopyPartResult"]["ETag"], "PartNumber": 2}]
    s3.complete_multipart_upload(Bucket="files", Key="big", UploadId=up, MultipartUpload={"Parts": parts})


@pytest.mark.parametrize("moto", [(), ("s3",)], ids=["stubs", "moto"])
def test_copies_and_uploads_in_parts_send_their_event(moto):
    """Probe S03: no event at all."""
    with Routes(moto=moto, stubs=None if moto else STUBS) as f:
        if moto:
            f.bucket()
            f.client("s3").put_object(Bucket="files", Key="small", Body=b"1234567")
        f.on("s3:files")
        s3 = f.client("s3")

        def act():
            s3.copy_object(Bucket="files", Key="copy", CopySource={"Bucket": "files", "Key": "small"})
            in_parts(s3)

        f.when(act).value  # noqa: B018
        assert names(f) == ["ObjectCreated:Copy", "ObjectCreated:CompleteMultipartUpload"]
        assert [o["key"] for o in objects(f)] == ["copy", "big"]
        assert [o["size"] for o in objects(f)] == ([7, 5 * MB + 7] if moto else [0, 0])  # stubs do not say the size
        assert ["versionId" in o for o in objects(f)] == [not moto, False]
        assert f.events[1]["Records"][0]["multipartUploadEventData"]["uploadId"]


@pytest.mark.parametrize("routed", [False, True], ids=["no-notification", "notification"])
@pytest.mark.parametrize("delivery", ["after", "at_once"])
def test_a_9_mb_upload_fileobj_triggers_the_s3_handler(routed, delivery):
    """boto3 uploads it in parts, in threads of its own. moto's PutObject for the parts is no event."""
    with Routes(delivery=delivery) as f:
        f.bucket()
        if routed:
            config = {"LambdaFunctionArn": arn("lambda", "scan"), "Events": ["s3:ObjectCreated:*"]}
            f.notify(LambdaFunctionConfigurations=[config])
        f.on("s3:files", "scan")
        s3 = f.client("s3")

        def act():
            s3.upload_fileobj(io.BytesIO(b"x" * 100), "files", "small.bin")
            s3.upload_fileobj(io.BytesIO(b"x" * 9 * MB), "files", "big.bin")

        f.when(act).value  # noqa: B018
        assert names(f) == ["ObjectCreated:Put", "ObjectCreated:CompleteMultipartUpload"]
        assert [(o["key"], o["size"]) for o in objects(f)] == [("small.bin", 100), ("big.bin", 9 * MB)]


def test_deletes_with_moto_and_versions():
    with Routes() as f:
        f.bucket()
        s3 = f.client("s3")
        f.on("s3:files", events=["ObjectRemoved:*"])

        def plain():
            for k in ("a", "b", "c"):
                s3.put_object(Bucket="files", Key=k, Body=b"1")
            s3.delete_object(Bucket="files", Key="a")
            s3.delete_objects(Bucket="files", Delete={"Objects": [{"Key": "b"}, {"Key": "c"}], "Quiet": True})

        f.when(plain).value  # noqa: B018
        assert names(f) == ["ObjectRemoved:Delete"] * 3
        assert [o["key"] for o in objects(f)] == ["a", "b", "c"]
        assert not any("size" in o or "versionId" in o for o in objects(f))
        f.seen.clear()

        def versioned():
            s3.put_bucket_versioning(Bucket="files", VersioningConfiguration={"Status": "Enabled"})
            first = s3.put_object(Bucket="files", Key="v", Body=b"1")["VersionId"]
            s3.put_object(Bucket="files", Key="v", Body=b"2")
            marker = s3.delete_object(Bucket="files", Key="v")["VersionId"]
            s3.delete_object(Bucket="files", Key="v", VersionId=first)
            return first, marker

        first, marker = f.when(versioned).value
        assert names(f) == ["ObjectRemoved:DeleteMarkerCreated", "ObjectRemoved:Delete"]
        assert [o["versionId"] for o in objects(f)] == [marker, first]


def test_deletes_with_stubs():
    deleted = [
        {"Key": "a"},
        {"Key": "b", "DeleteMarker": True, "DeleteMarkerVersionId": "m1"},
        {"Key": "c", "VersionId": "v7"},
    ]
    errors = [{"Key": "d", "Code": "AccessDenied"}]
    stubs = [
        {"service": "s3", "operation": "DeleteObjects", "response": {"Deleted": deleted, "Errors": errors}},
        {"service": "s3", "operation": "DeleteObject", "response": {"DeleteMarker": True, "VersionId": "m2"}},
    ]
    with Routes(moto=(), stubs=stubs) as f:
        f.on("s3:files")
        s3 = f.client("s3")

        def act():
            keys = [{"Key": "a"}, {"Key": "b"}, {"Key": "c", "VersionId": "v7"}, {"Key": "d"}]
            s3.delete_objects(Bucket="files", Delete={"Objects": keys})
            s3.delete_object(Bucket="files", Key="e")

        f.when(act).value  # noqa: B018
        kinds = ["Delete", "DeleteMarkerCreated", "Delete", "DeleteMarkerCreated"]
        assert names(f) == [f"ObjectRemoved:{k}" for k in kinds]
        assert [(o["key"], o.get("versionId")) for o in objects(f)] == [
            ("a", None),
            ("b", "m1"),
            ("c", "v7"),
            ("e", "m2"),
        ]


@pytest.mark.parametrize("moto", [(), ("sns",)], ids=["stubs", "moto"])
def test_publish_batch_sends_every_message_that_was_accepted(moto):
    """Probe N03: PublishBatch reached nobody."""
    failed = [{"Id": "b", "Code": "InternalError", "SenderFault": False}]
    answer = {"Successful": [{"Id": "a", "MessageId": "m-a"}], "Failed": failed}
    stub = {"service": "sns", "operation": "PublishBatch", "response": answer}
    with Routes(moto=moto, stubs=None if moto else [stub]) as f:
        if moto:
            f.topic()
        f.on("sns:orders")
        attributes = {"kind": {"DataType": "String", "StringValue": "order"}}
        entries = [{"Id": "a", "Message": "one", "Subject": "s", "MessageAttributes": attributes}]
        entries.append({"Id": "b", "Message": "two"})
        sns = f.client("sns")
        answered = f.when(lambda: sns.publish_batch(TopicArn=TOPIC, PublishBatchRequestEntries=entries)).value
        got = [e["Records"][0]["Sns"] for e in f.events]
        assert [s["Message"] for s in got] == (["one", "two"] if moto else ["one"])
        assert got[0]["MessageId"] == answered["Successful"][0]["MessageId"]
        assert (got[0]["Subject"], got[0]["TopicArn"]) == ("s", TOPIC)
        assert got[0]["MessageAttributes"] == {"kind": {"Type": "String", "Value": "order"}}


def test_the_event_types_a_consumer_is_for():
    with Routes(moto=(), stubs=[{"service": "s3", "operation": "DeleteObject", "response": {}}, *STUBS]) as f:
        f.on("s3:files", events=["s3:ObjectCreated:*"])
        s3 = f.client("s3")

        def act():
            s3.copy_object(Bucket="files", Key="copy", CopySource={"Bucket": "files", "Key": "small"})
            s3.delete_object(Bucket="files", Key="small")

        f.when(act)
        assert names(f) == ["ObjectCreated:Copy"]
        with pytest.raises(ValueError, match="'ObjectMade' is none of ObjectCreated:Put"):
            f.on("s3:files", events=["ObjectMade"])
        with pytest.raises(TypeError, match="events is for an s3: source"):
            f.on("sns:orders", events=["ObjectCreated:*"])


def test_a_list_of_s3_keys_has_at_most_1000():
    """ "The response might contain fewer keys but will never contain more"
    (https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html). moto gave all."""
    from moto.core import DEFAULT_ACCOUNT_ID
    from moto.s3.models import s3_backends

    from mockkit import Kit

    for limits, expected in ((True, (1000, True)), (False, (1002, False))):
        with Kit(strict=False, settle=0, moto=["s3"], limits=limits) as kit:
            kit.bucket("files", region=R)
            backend = s3_backends[DEFAULT_ACCOUNT_ID]["aws"]
            for n in range(1002):
                backend.put_object("files", f"k{n:04}", b"")
            import boto3

            s3 = boto3.client("s3", region_name=R)
            for call in (s3.list_objects_v2, s3.list_objects):
                page = call(Bucket="files", MaxKeys=5000)
                assert (len(page["Contents"]), page["IsTruncated"]) == expected
            assert len(s3.list_objects_v2(Bucket="files", MaxKeys=2)["Contents"]) == 2


def test_an_event_that_nobody_waits_for_is_no_failure():
    with Routes() as f:
        f.topic()
        f.queue("pack")
        f.queue("other")
        f.subscribe("sqs", "other", FilterPolicy='{"kind": ["order"]}')
        f.on("pack")
        f.publish("m", kind="refund")  # its only subscriber is not part of this test
        f.when(lambda: f.client("sqs").send_message(QueueUrl=f.queue("pack"), MessageBody="x"))
        f.story.check_flow()
        assert f.story.dropped("sns:orders") == []
