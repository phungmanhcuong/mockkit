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


def _item(i, size=1):
    return {"pk": {"S": f"k{i}"}, "v": {"S": "x" * size}}


@case(
    rule="dynamodb.batch-get.max-100",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BatchGetItem.html",
)
def batch_get_101(target, observe, table):
    ddb = target.client("dynamodb")

    def get(n):
        keys = [{"pk": {"S": f"k{i}"}} for i in range(n)]
        return lambda: ddb.batch_get_item(RequestItems={table: {"Keys": keys}})

    observe.call("get_100", get(100))
    observe.call("get_101", get(101))


@case(
    rule="dynamodb.transact-write.max-100",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html",
)
def transact_write_101(target, observe, table):
    ddb = target.client("dynamodb")

    def write(n):
        items = [{"Put": {"TableName": table, "Item": _item(i)}} for i in range(n)]
        return lambda: ddb.transact_write_items(TransactItems=items)

    observe.call("write_100", write(100))
    observe.call("write_101", write(101))


@case(
    rule="dynamodb.item.max-400kb",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html",
)
def item_over_400_kb(target, observe, table):
    ddb = target.client("dynamodb")
    # the item size counts attribute names and values; "pk" + "k0" + "v" + the value
    for name, size in (("at_limit", 409_600 - 2 - 2 - 1), ("one_over", 409_600 - 2 - 2 - 1 + 1)):
        observe.call(name, lambda size=size: ddb.put_item(TableName=table, Item=_item(0, size)))


@case(
    rule="dynamodb.batch-write.duplicate-key",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BatchWriteItem.html",
)
def batch_write_duplicate(target, observe, table):
    ddb = target.client("dynamodb")
    items = [{"PutRequest": {"Item": _item(1)}}, {"PutRequest": {"Item": _item(1)}}]
    observe.call("duplicate", lambda: ddb.batch_write_item(RequestItems={table: items}))


@case(
    rule="dynamodb.condition-failed.return-values",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_PutItem.html",
)
def condition_failed_old_item(target, observe, table):
    from botocore.exceptions import ClientError

    ddb = target.client("dynamodb")
    ddb.put_item(TableName=table, Item=_item(1, 3))
    try:
        ddb.put_item(
            TableName=table,
            Item=_item(1, 5),
            ConditionExpression="attribute_not_exists(pk)",
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as e:
        observe.value("error_code", e.response["Error"]["Code"])
        observe.value("status", e.response["ResponseMetadata"]["HTTPStatusCode"])
        observe.value("old_item_returned", e.response.get("Item") == _item(1, 3))


@case(
    rule="dynamodb.transact-write.cancel-reasons",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html",
)
def transaction_cancel_reasons(target, observe, table):
    from botocore.exceptions import ClientError

    ddb = target.client("dynamodb")
    ddb.put_item(TableName=table, Item=_item(2))
    items = [
        {"Put": {"TableName": table, "Item": _item(3)}},
        {"Put": {"TableName": table, "Item": _item(2), "ConditionExpression": "attribute_not_exists(pk)"}},
    ]
    try:
        ddb.transact_write_items(TransactItems=items)
    except ClientError as e:
        observe.value("error_code", e.response["Error"]["Code"])
        observe.value("reasons", [r.get("Code") for r in e.response.get("CancellationReasons", [])])
    observe.call("first_item_not_written", lambda: ddb.get_item(TableName=table, Key={"pk": {"S": "k3"}}))
    observe.value("k3_exists", "Item" in ddb.get_item(TableName=table, Key={"pk": {"S": "k3"}}))


@case(
    rule="dynamodb.scan.limit-before-filter",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_Scan.html",
)
def scan_limit_applies_before_filter(target, observe, table):
    ddb = target.client("dynamodb")
    for i in range(5):
        ddb.put_item(TableName=table, Item={"pk": {"S": f"s{i}"}, "n": {"N": str(i)}})
    out = ddb.scan(TableName=table, Limit=2, FilterExpression="n = :x", ExpressionAttributeValues={":x": {"N": "4"}})
    observe.value("count", out["Count"])
    observe.value("scanned_count", out["ScannedCount"])
    observe.value("has_last_key", "LastEvaluatedKey" in out)


@case(
    rule="dynamodb.empty-set.refused",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.NamingRulesDataTypes.html",
)
def empty_string_set(target, observe, table):
    ddb = target.client("dynamodb")
    observe.call("empty_ss", lambda: ddb.put_item(TableName=table, Item={"pk": {"S": "e"}, "tags": {"SS": []}}))


@case(
    rule="dynamodb.index.consistent-read-refused",
    needs=("gsi_table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GSI.html",
)
def consistent_read_on_gsi(target, observe, gsi_table):
    ddb = target.client("dynamodb")
    kw = {
        "TableName": gsi_table,
        "IndexName": "by_owner",
        "KeyConditionExpression": "#o = :o",
        "ExpressionAttributeNames": {"#o": "owner"},
        "ExpressionAttributeValues": {":o": {"S": "ann"}},
    }
    observe.call("eventually_consistent", lambda: ddb.query(**kw))
    observe.call("consistent", lambda: ddb.query(ConsistentRead=True, **kw))


@case(
    rule="dynamodb.put-item.return-all-old",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_PutItem.html",
)
def put_item_return_all_old(target, observe, table):
    ddb = target.client("dynamodb")
    first = ddb.put_item(TableName=table, Item=_item(1, 2), ReturnValues="ALL_OLD")
    observe.value("first_has_attributes", "Attributes" in first)
    second = ddb.put_item(TableName=table, Item=_item(1, 4), ReturnValues="ALL_OLD")
    observe.value("second_old_item", second.get("Attributes") == _item(1, 2))


@case(
    rule="dynamodb.region.other-region-client",
    needs=("table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html",
)
def table_called_from_another_region(target, observe, table):
    there = target.client("dynamodb", region="us-west-2")
    observe.call("other_region", lambda: there.get_item(TableName=table, Key={"pk": {"S": "a"}}))


@case(
    rule="dynamodb.query.empty-page-with-key",
    needs=("sorted_table",),
    source="https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_Query.html",
)
def query_page_emptied_by_the_filter(target, observe, sorted_table):
    ddb = target.client("dynamodb")
    for i in range(3):
        ddb.put_item(TableName=sorted_table, Item={"pk": {"S": "p"}, "sk": {"S": f"s{i}"}, "n": {"N": str(i)}})
    kw = {
        "TableName": sorted_table,
        "Limit": 2,
        "KeyConditionExpression": "pk = :p",
        "FilterExpression": "n = :two",
        "ExpressionAttributeValues": {":p": {"S": "p"}, ":two": {"N": "2"}},
    }
    first = ddb.query(**kw)
    observe.value("first_count", first["Count"])
    observe.value("first_scanned", first["ScannedCount"])
    observe.value("first_has_key", "LastEvaluatedKey" in first)
    second = ddb.query(ExclusiveStartKey=first["LastEvaluatedKey"], **kw)
    observe.value("second_items", [i["sk"]["S"] for i in second["Items"]])
