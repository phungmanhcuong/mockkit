"""Design B, `"strict_pages": true`: page N+1 is answered only for the token page N returned, so code that drops the
token gets no page. The token names come from botocore's own paginators, or are `NextToken` where it has none."""

import boto3
import pytest

from mockkit import AwsMock, Kit, MockError

R = "us-east-1"


def S(service, operation, response, **kw):
    return {"service": service, "operation": operation, "response": response, "strict_pages": True, **kw}


KEY = {"pk": "o-2", "n": 2}
QUERY = [
    S("dynamodb", "Query", {"Items": [{"pk": "o-1"}], "LastEvaluatedKey": KEY}, plain=True, match={"TableName": "t"}),
    S("dynamodb", "Query", {"Items": [{"pk": "o-3"}]}, plain=True, match={"TableName": "t"}),
]


def table():
    return boto3.resource("dynamodb", region_name=R).Table("t")


def orders(send_token=True):
    """Every item of a query, page by page: the loop the AWS guide shows. Without the token it is the usual bug."""
    from boto3.dynamodb.conditions import Key

    items, more = [], {}
    while True:
        page = table().query(KeyConditionExpression=Key("pk").eq("x"), **more)
        items += page["Items"]
        if "LastEvaluatedKey" not in page:
            return items
        more = {"ExclusiveStartKey": page["LastEvaluatedKey"]} if send_token else {}


def test_a_loop_that_sends_the_token_gets_every_page():
    with AwsMock(QUERY) as m:
        assert [i["pk"] for i in orders()] == ["o-1", "o-3"]
    assert m.unused() == []


def test_a_loop_that_drops_the_token_gets_no_page_and_the_reason():
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": QUERY})
    with kit, kit.expect_no_stub(), pytest.raises(MockError) as e:
        orders(send_token=False)
    text = str(e.value)
    assert "page 1 returned a token this request does not send" in text and "ExclusiveStartKey" in text
    assert "inline#aws[1]" in text and "page 2 is answered only for the token page 1 returned" in text
    assert len(kit.aws.calls) == 2


def test_times_1_on_the_first_page_does_not_hide_the_dropped_token():
    first, last = QUERY
    kit = Kit(settle=0, strict=False)
    kit.load_doc({"aws": [{**first, "times": 1}, last, *QUERY]})  # a second listing with the same match follows
    with kit, kit.expect_no_stub(), pytest.raises(MockError, match="page 1 returned a token this request does not"):
        orders(send_token=False)


def test_a_dropped_token_does_not_get_the_first_page_of_the_next_listing():
    """The same match, no `times`: the second listing would answer the call, and the code would read wrong items."""
    kit = Kit(settle=0, strict=False)
    kit.load_doc(
        {"aws": [*QUERY, S("dynamodb", "Query", {"Items": [{"pk": "x"}]}, plain=True, match={"TableName": "t"})]}
    )
    with kit, kit.expect_no_stub(), pytest.raises(MockError) as e:
        orders(send_token=False)
    assert "inline#aws[2]: not looked at: the token of an earlier listing was dropped" in str(e.value)


def test_another_token_gets_no_page():
    with AwsMock(QUERY):
        assert "LastEvaluatedKey" in table().query(KeyConditionExpression="pk = :p")
        with pytest.raises(MockError, match=r"page 2 is answered only for the token page 1 returned"):
            table().query(KeyConditionExpression="pk = :p", ExclusiveStartKey={"pk": "o-1", "n": 1})


def test_page_2_is_not_answered_before_page_1():
    with AwsMock(QUERY), pytest.raises(MockError, match="page 2 is answered after page 1"):
        table().query(KeyConditionExpression="pk = :p", ExclusiveStartKey=KEY)


def test_a_finished_listing_can_start_again_and_a_page_can_be_asked_twice():
    with AwsMock(QUERY):
        assert len(orders()) == len(orders()) == 2
        table().query(KeyConditionExpression="pk = :p")
        for _ in range(2):  # a retry of page 2 sends the same token
            assert table().query(KeyConditionExpression="pk = :p", ExclusiveStartKey=KEY)["Items"] == [{"pk": "o-3"}]


RECORDS = [{"Name": f"{n}.example.com.", "Type": "A"} for n in "abc"]
PAGED = {
    # several tokens at once; the third is left out by page 1 and must then not be sent
    "route53.ListResourceRecordSets": (
        {"HostedZoneId": "Z1"},
        [
            {
                "ResourceRecordSets": RECORDS[:1],
                "IsTruncated": True,
                "NextRecordName": "b.example.com.",
                "NextRecordType": "A",
            },
            {
                "ResourceRecordSets": RECORDS[1:2],
                "IsTruncated": True,
                "NextRecordName": "c.example.com.",
                "NextRecordType": "A",
                "NextRecordIdentifier": "blue",
            },
            {"ResourceRecordSets": RECORDS[2:], "IsTruncated": False},
        ],
    ),
    "s3.ListObjectsV2": (
        {"Bucket": "b"},
        [
            {"Contents": [{"Key": "a"}], "IsTruncated": True, "NextContinuationToken": "t1"},
            {"Contents": [{"Key": "b"}], "IsTruncated": False},
        ],
    ),
    "s3.ListObjects": (  # the token is `NextMarker || Contents[-1].Key`
        {"Bucket": "b"},
        [
            {"Contents": [{"Key": "a"}], "IsTruncated": True},
            {"Contents": [{"Key": "b"}], "IsTruncated": False},
        ],
    ),
    "kinesis.DescribeStream": (  # the token is inside the answer
        {"StreamName": "s"},
        [
            {"StreamDescription": {"Shards": [{"ShardId": "shard-0"}], "HasMoreShards": True}},
            {"StreamDescription": {"Shards": [{"ShardId": "shard-1"}], "HasMoreShards": False}},
        ],
    ),
    "textract.GetDocumentAnalysis": ({"JobId": "j"}, [{"Blocks": [], "NextToken": "n"}, {"Blocks": []}]),
    "lambda.ListFunctions": ({}, [{"Functions": [], "NextMarker": "n"}, {"Functions": []}]),
}


@pytest.mark.parametrize("target", PAGED)
def test_the_tokens_are_those_of_botocores_paginators(target):
    import botocore

    service, operation = target.split(".")
    params, pages = PAGED[target]
    client, method = boto3.client(service, region_name=R), botocore.xform_name(operation)
    stubs = [S(service, operation, p) for p in pages]
    if client.can_paginate(method):
        with AwsMock(stubs) as m:
            assert len(list(client.get_paginator(method).paginate(**params))) == len(pages)
        assert m.unused() == []
    with AwsMock(stubs):
        getattr(client, method)(**params)
        with pytest.raises(MockError, match="page 1 returned a token this request does not send"):
            getattr(client, method)(**params)


def test_one_of_several_tokens_dropped_gets_no_page():
    params, pages = PAGED["route53.ListResourceRecordSets"]
    r53 = boto3.client("route53", region_name=R)
    with AwsMock([S("route53", "ListResourceRecordSets", p) for p in pages]):
        r53.list_resource_record_sets(**params)
        r53.list_resource_record_sets(**params, StartRecordName="b.example.com.", StartRecordType="A")
        with pytest.raises(MockError, match="page 3 is answered only for the token page 2 returned.*blue"):
            r53.list_resource_record_sets(**params, StartRecordName="c.example.com.", StartRecordType="A")


def test_two_listings_in_one_file_are_two_chains():
    def pages(name):
        match = {"ScanIndexForward": name == "a"}
        first = {"Items": [{"pk": name + "1"}], "LastEvaluatedKey": {"pk": name}}
        return [
            S("dynamodb", "Query", first, plain=True, match=match),
            S("dynamodb", "Query", {"Items": [{"pk": name + "2"}]}, plain=True, match=match),
        ]

    def ask(forward, **more):
        return table().query(KeyConditionExpression="pk = :p", ScanIndexForward=forward, **more)["Items"][0]["pk"]

    with AwsMock(pages("a") + pages("b")) as m:
        got = [
            ask(True),
            ask(False),
            ask(False, ExclusiveStartKey={"pk": "b"}),
            ask(True, ExclusiveStartKey={"pk": "a"}),
        ]
    assert got == ["a1", "b1", "b2", "a2"] and m.unused() == []


@pytest.mark.parametrize(
    "stub,message",
    [
        (S("dynamodb", "GetItem", {}), "`strict_pages`: dynamodb.GetItem has no pages"),
        (S("dynamodb", "Query", {}, strict_pages="yes"), "`strict_pages` must be true or false"),
        (
            {
                "service": "dynamodb",
                "operation": "Query",
                "error": {"code": "ThrottlingException"},
                "strict_pages": True,
            },
            "`strict_pages` needs a `response`",
        ),
        (
            S("s3", "ListObjectsV2", {"Contents": [], "NextContinuationToken": "t"}),
            "NextContinuationToken.*without `IsTruncated`",
        ),
        (
            S("textract", "GetDocumentAnalysis", {"Blocks": []}, paged={"list": "Blocks", "size": 1000}),
            "`paged` makes the pages of its list itself",
        ),
    ],
)
def test_a_stub_that_cannot_be_a_page_fails_at_load(stub, message):
    with pytest.raises(MockError, match=message):
        AwsMock([stub])
