"""0.11: file contents named in a mock file ({"$file": ...}, body_file), and `$` keys that are a spelling mistake."""

import json

import boto3
import pytest
import requests

from mockkit import Kit, MockError
from mockkit.aws import AwsMock

PDF = b"%PDF-1.7\x00\xff\xfe raw bytes"
R = "us-east-1"


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "a.pdf").write_bytes(PDF)
    return tmp_path


def mock_file(folder, doc, name="m.json"):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def get_object(content, **more):
    return {"aws": [{"service": "s3", "operation": "GetObject", "response": {"Body": content}, **more}]}


# -- {"$file": ...} --------------------------------------------------------------------------------------------------
def test_a_body_comes_from_a_file_next_to_the_mock_file(folder):
    with Kit(mock_file(folder, get_object({"$file": "a.pdf"}))):
        s3 = boto3.client("s3", region_name=R)
        assert s3.get_object(Bucket="b", Key="k")["Body"].read() == PDF
        assert s3.get_object(Bucket="b", Key="k")["Body"].read() == PDF, "each call gets the whole file"


def test_the_path_counts_from_the_file_that_names_it_also_when_included(folder):
    mock_file(folder, get_object({"$file": "../a.pdf"}), "shared/s3.json")
    with Kit(mock_file(folder, {"include": "shared/s3.json"})):
        assert boto3.client("s3", region_name=R).get_object(Bucket="b", Key="k")["Body"].read() == PDF


def test_a_blob_that_is_no_stream_takes_a_file_too(folder):
    doc = {"aws": [{"service": "secretsmanager", "operation": "GetSecretValue"}]}
    doc["aws"][0]["response"] = {"SecretBinary": {"$file": "a.pdf"}}
    with Kit(mock_file(folder, doc)):
        got = boto3.client("secretsmanager", region_name=R).get_secret_value(SecretId="x")
        assert got["SecretBinary"] == PDF


def test_a_request_is_compared_with_a_file(folder):
    doc = {"aws": [{"service": "s3", "operation": "PutObject", "match": {"Body": {"$file": "a.pdf"}}}]}
    with Kit(mock_file(folder, doc)) as kit:
        s3 = boto3.client("s3", region_name=R)
        s3.put_object(Bucket="b", Key="k", Body=PDF)
        with kit.expect_no_stub(), pytest.raises(MockError, match="match.Body: stub wants"):
            s3.put_object(Bucket="b", Key="k", Body=b"other")
        with kit.expect_no_stub(), pytest.raises(MockError) as e:
            s3.put_object(Bucket="b", Key="k", Body=b"other" * 100_000)
        assert "characters)" in str(e.value).split("match.Body", 1)[1], "a big file is not printed whole"


@pytest.mark.parametrize("content", [{"$file": "a.pdf"}, {"$b64": "AP8="}])
def test_plain_dynamodb_values_hold_bytes(folder, content):
    want = PDF if "$file" in content else b"\x00\xff"
    doc = {"aws": [{"service": "dynamodb", "operation": "GetItem", "plain": True, "match": {"Key": {"pk": content}}}]}
    doc["aws"][0]["response"] = {"Item": {"data": content, "all": [content]}}
    with Kit(mock_file(folder, doc)):
        item = boto3.resource("dynamodb", region_name=R).Table("t").get_item(Key={"pk": want})["Item"]
        assert item["data"].value == want and item["all"][0].value == want


def test_a_missing_file_is_said_when_the_mock_file_loads(folder):
    with pytest.raises(MockError, match=r"m\.json#aws\[0\]: \$file: .*b\.pdf"):
        Kit(mock_file(folder, get_object({"$file": "b.pdf"})))


@pytest.mark.parametrize("value", [3, "", None, ["a.pdf"]])
def test_file_takes_a_path(folder, value):
    with pytest.raises(MockError, match=r"`\$file` takes a path"):
        Kit(mock_file(folder, get_object({"$file": value})))


def test_a_file_where_the_service_sends_text_is_refused_by_name_not_by_content(folder):
    doc = {"aws": [{"service": "sqs", "operation": "SendMessage", "response": {"MessageId": {"$file": "a.pdf"}}}]}
    with pytest.raises(MockError) as e:
        Kit(mock_file(folder, doc))
    assert "response.MessageId" in str(e.value) and "{'$file': 'a.pdf'}" in str(e.value)
    assert "$b64" not in str(e.value)


# -- body_file -------------------------------------------------------------------------------------------------------
def test_an_http_answer_comes_from_a_file(folder):
    stub = {"path": "/label.pdf", "body_file": "a.pdf", "headers": {"Content-Type": "application/pdf"}}
    with Kit(mock_file(folder, {"http": [stub]})) as kit:
        got = requests.get(kit.url + "/label.pdf", timeout=5)
        assert (got.content, got.headers["Content-Type"]) == (PDF, "application/pdf")


@pytest.mark.parametrize(
    ("stub", "said"),
    [
        ({"body_file": "b.pdf"}, r"body_file: .*b\.pdf"),
        ({"body_file": 3}, "`body_file` must be a path"),
        ({"body_file": "a.pdf", "text": "x"}, "all give the response; keep one"),
        ({"json": {"$file": "a.pdf"}}, "use `body_file`"),
        ({"json": {"label": [{"$file": "a.pdf"}]}}, "use `body_file`"),
    ],
)
def test_wrong_use_of_a_file_in_an_http_stub(folder, stub, said):
    with pytest.raises(MockError, match=said):
        Kit(mock_file(folder, {"http": [{"path": "/x", **stub}]}))


def test_files_in_the_mock_folder_of_a_test_are_not_orphans(pytester):
    pytester.makepyfile(
        test_label="""
        import boto3, requests
        def test_label(mockkit):
            assert boto3.client("s3", region_name="us-east-1").get_object(Bucket="b", Key="k")["Body"].read() == b"[1]"
            assert requests.get(mockkit.url + "/x", timeout=5).content == b"[2]"
        """
    )
    doc = get_object({"$file": "body.json"}, match={"Bucket": "b"})
    doc["http"] = [{"path": "/x", "body_file": "page.json"}]
    folder = pytester.path / "mocks/test_label"
    mock_file(folder, doc, "test_label.json")
    (folder / "body.json").write_text("[1]")
    (folder / "page.json").write_text("[2]")
    pytester.runpytest().assert_outcomes(passed=1)
    (folder / "left_over.json").write_text("[3]")
    result = pytester.runpytest()
    result.stdout.fnmatch_lines(["*no test in test_label.py uses ?'left_over.json'?*"])


# -- a `$` key that is a spelling mistake ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("wrong", "right"),
    [
        ("$regx", "$regex"),
        ("$Regex", "$regex"),
        ("$exist", "$exists"),
        ("$josn", "$json"),
        ("$unorderd", "$unordered"),
        ("$files", "$file"),
        ("$base64", "$b64"),
    ],
)
@pytest.mark.parametrize("place", ["match", "response"])
def test_a_misspelled_operator_is_refused_with_the_right_one(wrong, right, place):
    body = {place: {"Body": {wrong: "x"}}}
    op = "PutObject" if place == "match" else "GetObject"
    with pytest.raises(MockError, match=rf"`\{wrong}`: did you mean `\{right}`\?"):
        AwsMock([{"service": "s3", "operation": op, **body}])


def test_also_in_http_verify_and_deep_inside():
    with pytest.raises(MockError, match=r"did you mean `\$regex`"), Kit() as kit:
        kit.load_doc({"http": [{"path": "/x", "match": {"json": {"a": [{"b": {"$regx": "x"}}]}}}]})
    with pytest.raises(MockError, match=r"did you mean `\$exists`"), Kit() as kit:
        kit.verify("sqs.SendMessage", times=0, match={"MessageBody": {"$exist": True}})


@pytest.mark.parametrize("key", ["$ref", "$set", "$in", "$eq", "$schema", "$expr", "$type", "$size", "$field", "$text"])
def test_other_dollar_keys_are_data(key):
    """Requests and answers use them: JSON Schema, MongoDB, OData."""
    body = {"filter": {key: "x"}}
    with Kit() as kit:
        kit.load_doc({"http": [{"method": "POST", "path": "/find", "match": {"json": body}, "json": body}]})
        assert requests.post(kit.url + "/find", json=body, timeout=5).json() == body


def test_bucket_content_takes_the_same_word(folder):
    doc = {"resources": {"buckets": {"in-files": {"a.pdf": {"$file": "a.pdf"}, "b.pdf": {"file": "a.pdf"}}}}}
    with Kit(mock_file(folder, doc), moto=["s3"]) as kit:
        assert kit.objects("in-files") == {"a.pdf": PDF, "b.pdf": PDF}


def test_response_file_in_the_mock_folder_of_a_test_is_no_orphan(pytester):
    pytester.makepyfile(
        test_x="""
        import boto3
        def test_x(mockkit):
            assert boto3.client("sqs", region_name="us-east-1").list_queues()["QueueUrls"] == ["q"]
        """
    )
    stub = {"service": "sqs", "operation": "ListQueues", "response_file": "queues.json"}
    folder = pytester.path / "mocks/test_x"
    mock_file(folder, {"aws": [stub]}, "test_x.json")
    mock_file(folder, {"QueueUrls": ["q"]}, "queues.json")
    pytester.runpytest().assert_outcomes(passed=1)
