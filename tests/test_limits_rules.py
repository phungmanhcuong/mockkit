"""What each kind of rule in mockkit.limits counts: sizes of DynamoDB items, sums over a batch, one item or Id twice,
rules for one value of another field. No client and no moto, so mutation testing can run them often."""

import pytest
from limit_calls import ATTRIBUTE, KB400, MIB, item, put

from mockkit import MockError, limits


def text(service, operation, request):
    got = limits.check(service, operation, request)
    return got and got["message"]


DUPLICATE = "Provided list of item keys contains duplicates"
MANY_ON_ONE = "Transaction request cannot include multiple operations on one item"


def test_the_same_item_twice_in_a_batch():
    delete = {"DeleteRequest": {"Key": item(1)}}
    other = {"PutRequest": {"Item": {**item(1), "v": {"S": "changed"}}}}

    def write(**tables):
        return text("dynamodb", "BatchWriteItem", {"RequestItems": tables})

    assert write(t=[put(1), put(1)]) == DUPLICATE
    assert write(t=[delete, other]) == DUPLICATE  # the delete names the key, so the put's key is known
    assert write(t=[delete, delete]) == DUPLICATE
    assert write(t=[put(1), put(2)]) is None
    assert write(t=[put(1)], u=[put(1)]) is None  # another table
    assert write(t=[put(1), other]) is None  # neither names its key: only moto, with the table, can tell
    keys = {"RequestItems": {"t": {"Keys": [item(1), item(2), item(1)]}}}
    assert text("dynamodb", "BatchGetItem", keys) == DUPLICATE
    one, same = {"pk": {"B": b"\xff"}, "sk": {"S": "x"}}, {"sk": {"S": "x"}, "pk": {"B": b"\xff"}}
    assert text("dynamodb", "BatchGetItem", {"RequestItems": {"t": {"Keys": [one, same]}}}) == DUPLICATE


def test_two_actions_on_one_item_in_a_transaction():
    key = {"TableName": "t", "Key": item(1)}
    check, update, delete = {"ConditionCheck": key}, {"Update": key}, {"Delete": key}
    write = {"Put": {"TableName": "t", "Item": {**item(1), "v": {"S": "x"}}}}

    def write_all(*actions):
        return text("dynamodb", "TransactWriteItems", {"TransactItems": list(actions)})

    for pair in ((check, update), (update, delete), (write, check), (update, write)):
        assert write_all(*pair) == MANY_ON_ONE
    assert write_all(update, {"Update": {"TableName": "u", "Key": item(1)}}) is None
    assert write_all(update, {"Update": {"TableName": "t", "Key": item(2)}}) is None


@pytest.mark.parametrize(
    "value, size",
    [
        ({"S": ""}, 0),
        ({"S": "é"}, 2),
        ({"B": b"\xff\x00"}, 2),
        ({"BOOL": False}, 1),
        ({"NULL": True}, 1),
        ({"N": "0"}, 1),
        ({"N": "7"}, 2),
        ({"N": "12"}, 2),
        ({"N": "-123.4"}, 3),
        ({"N": "1200"}, 2),  # zeros at the ends are not stored
        ({"N": "0.0012E5"}, 2),
        ({"N": "123e45"}, 3),
        ({"SS": ["ab", "c"]}, 3),
        ({"NS": ["12", "3"]}, 4),
        ({"BS": [b"abc"]}, 3),
        ({"L": []}, 3),
        ({"L": [{"S": "ab"}, {"N": "7"}]}, 3 + 2 + 2 + 2),
        ({"M": {}}, 3),
        ({"M": {"k": {"S": "ab"}}}, 3 + 1 + 1 + 2),
    ],
)
def test_the_size_of_a_dynamodb_value_follows_the_documented_rules(value, size):
    assert limits.item_size({"näme": value}) == 5 + size


def test_the_documented_example_item_has_23_bytes():
    assert limits.item_size({"shirt-color": {"S": "R"}, "shirt-size": {"S": "M"}}) == 23


def test_an_update_counts_its_key_and_the_values_it_sets():
    big = {"S": "x" * (KB400 - 5)}

    def update(expression, **values):
        request = {
            "Key": item(3),  # 5 bytes
            "UpdateExpression": expression,
            "ExpressionAttributeNames": {"#n": "name"},
            "ExpressionAttributeValues": {f":{k}": v for k, v in values.items()},
        }
        return text("dynamodb", "UpdateItem", request)

    too_big = "Item size to update has exceeded the maximum allowed size"
    assert update("SET a.b = :v", v=big) is None  # exactly 400 KB with the key
    assert update("SET a.b = :v, c[0] = :w", v=big, w={"BOOL": True}) == too_big
    assert update("SET a = :v", v=big) == too_big  # the name counts too
    assert update("SET #n = :v REMOVE x", v={"S": "x" * (KB400 - 9)}) is None
    assert update("set #n = :v remove x", v={"S": "x" * (KB400 - 8)}) == too_big
    assert update("SET a = if_not_exists(a, :v)", v=big) is None  # maybe not stored: not counted
    assert update("SET a.b = :other", v=big) is None
    assert text("dynamodb", "UpdateItem", {"Key": item(3)}) is None
    without_names = {"UpdateExpression": "SET a = :v", "ExpressionAttributeValues": {":v": big}}
    assert text("dynamodb", "UpdateItem", {"Key": item(3), **without_names}) == too_big
    assert text("dynamodb", "UpdateItem", without_names) is None  # 5 bytes less
    assert text("dynamodb", "UpdateItem", {"UpdateExpression": "SET a = :v"}) is None


def test_an_empty_set_is_found_at_any_depth_and_an_empty_list_or_map_is_fine():
    def put_item(value):
        return text("dynamodb", "PutItem", {"Item": {**item(1), "v": value}})

    message = "1 validation error detected: One or more parameter values were invalid: An %s set  may not be empty"
    assert put_item({"SS": []}) == message % "string"
    assert put_item({"L": [{"S": ""}, {"M": {"k": {"NS": []}}}]}) == message % "number"
    assert put_item({"M": {"k": {"BS": []}}}) == message % "binary"
    assert put_item({"L": [{"SS": []}, {"NS": []}]}) == message % "string"
    for fine in ({"L": []}, {"M": {}}, {"S": ""}, {"SS": ["a"]}, {"NULL": True}):
        assert put_item(fine) is None


def test_a_fifo_queue_takes_no_delay_per_message():
    def send(queue, delay):
        return text("sqs", "SendMessage", {"QueueUrl": queue, "MessageBody": "x", "DelaySeconds": delay})

    assert send("https://sqs/1/q", 5) is None and send("https://sqs/1/qfifo", 5) is None
    assert send("https://sqs/1/q.fifo", 0) is None
    assert send("https://sqs/1/q.fifo", 5) == (
        "Value 5 for parameter DelaySeconds is invalid. Reason: The request include parameter that is not valid for "
        "this queue type."
    )


def test_batch_ids_and_sizes_name_the_entry_and_the_total():
    twice = {"Entries": [{"Id": "a"}, {"Id": "b"}, {"Id": "b"}]}
    assert text("sqs", "DeleteMessageBatch", twice) == "Id b repeated."
    halves = {"Entries": [{"Id": str(i), "MessageBody": "é" * 262144} for i in range(2)]}
    assert text("sqs", "SendMessageBatch", halves) is None  # 1 MiB
    halves["Entries"][1]["MessageAttributes"] = ATTRIBUTE
    assert text("sqs", "SendMessageBatch", halves) == (
        "Batch requests cannot be longer than 1048576 bytes. You have sent 1048586 bytes."
    )


def test_message_attributes_count_with_name_type_and_value():
    for service, operation, field, most in (
        ("sqs", "SendMessage", "MessageBody", MIB),
        ("sns", "Publish", "Message", 256 * 1024),
    ):
        at = {
            field: "x" * (most - 14),
            "MessageAttributes": {"é": {"DataType": "Binary.p", "BinaryValue": b"\xff" * 4}},
        }
        assert text(service, operation, at) is None
        assert text(service, operation, {**at, field: at[field] + "x"})
        empty = {"a": {"DataType": "String", "StringValue": ""}}  # 7 bytes
        assert text(service, operation, {field: "x" * (most - 7), "MessageAttributes": empty}) is None


def test_a_lambda_payload_has_the_limit_of_its_invocation_type():
    def invoke(size, **more):
        got = limits.check("lambda", "Invoke", {"FunctionName": "f", "Payload": b"x" * size, **more})
        return got and (got["code"], got["status"], got["message"])

    def refused(size, kind, most):
        text = f"{size} byte payload is too large for the {kind} invocation type (limit {most} bytes)"
        return "RequestEntityTooLargeException", 413, text

    assert invoke(2 * MIB) is None and invoke(2 * MIB, InvocationType="RequestResponse") is None
    assert invoke(6 * MIB + 1, InvocationType="RequestResponse") == refused(6 * MIB + 1, "RequestResponse", 6 * MIB)
    assert invoke(MIB + 1, InvocationType="Event") == refused(MIB + 1, "Event", MIB)
    assert invoke(7 * MIB, InvocationType="DryRun") is None  # no documented limit


def test_part_numbers_start_at_one():
    assert (
        text("s3", "UploadPart", {"PartNumber": 0}) == "Part number must be an integer between 1 and 10000, inclusive"
    )
    assert text("s3", "UploadPart", {"PartNumber": 1}) is None
    parts = {"MultipartUpload": {"Parts": [{"PartNumber": "no number"}, {"PartNumber": 10001}]}}
    assert text("s3", "CompleteMultipartUpload", parts)


# --- the parts around the rules: the switch, the hint, a resource's own limit, entries, caps --------------------------


def test_the_switch_takes_three_values_and_names_the_place_of_another():
    assert [limits.mode(v, "x") for v in (True, False, "warn")] == [True, False, "warn"]
    with pytest.raises(MockError) as e:
        limits.mode("off", "orders.json")
    assert str(e.value) == "orders.json: `limits` is true, false or \"warn\", got 'off'"


def test_the_hint_names_the_limit_the_request_the_page_and_the_switch():
    got = limits.check("sns", "Publish", {"Message": "x" * 262145})
    assert got["hint"] == (
        "mockkit limit: 262144 bytes, body and message attributes together (a topic's `MaximumMessageSize` changes "
        "it); this request has 262145 (https://docs.aws.amazon.com/sns/latest/api/API_Publish.html); "
        'switch off with "limits": false in the mock file, Kit(limits=False) or ini mockkit_limits'
    )
    assert (got["code"], got["status"], got["message"]) == (
        "InvalidParameter",
        400,
        "Invalid parameter: Message too long",
    )


def test_a_resource_can_have_its_own_limit():
    asked = []

    def raised(arn):
        asked.append(arn)
        return {"arn:big": 300000, "arn:small": 1024}.get(arn)

    def publish(size, **target):
        return limits.check("sns", "Publish", {"Message": "x" * size, **target}, raised)

    assert publish(300000, TopicArn="arn:big") is None and publish(300001, TopicArn="arn:big")
    assert publish(1024, TopicArn="arn:small") is None
    assert publish(1025, TopicArn="arn:small")["rule"]["max"] == 1024
    assert publish(262144, TopicArn="arn:other") is None and publish(262145, TopicArn="arn:other")
    assert publish(262145, PhoneNumber="1")
    assert set(asked) == {"arn:big", "arn:small", "arn:other", ""}
    asked.clear()
    assert limits.check("sqs", "SendMessage", {"MessageBody": "x"}, raised) is None and not asked


def test_the_size_of_events_counts_what_the_guide_counts():
    entry = {"Source": "s", "DetailType": "dt", "Detail": "é", "Resources": ["r1", "r2"]}  # 1 + 2 + 2 + 4 = 9
    rest = {"Source": "s", "DetailType": "d", "Detail": "x" * (MIB - 9 - 14 - 2)}
    assert limits.check("events", "PutEvents", {"Entries": [{**entry, "Time": "2026-12-22"}, rest]}) is None
    twice = limits.check("events", "PutEvents", {"Entries": [{**entry, "Time": 0}, {**rest, "Time": 0}]})
    assert twice["message"] == "Total size of the entries in the request is over the limit."
    assert f"this request has {MIB + 14} " in twice["hint"]
    ignored = {**rest, "EventBusName": "a-long-name", "TraceHeader": "x"}
    assert limits.check("events", "PutEvents", {"Entries": [{**entry, "Time": 0}, ignored]}) is None


def test_the_entries_that_fail_alone_and_how_the_answer_says_so():
    entries = [{"Id": "none"}] + [{"Id": f"e{i}", "DelaySeconds": d} for i, d in enumerate((0, -1, 900, 901))]
    failed = limits.failed_entries("sqs", "SendMessageBatch", {"Entries": entries})
    text = "Value {} for parameter DelaySeconds is invalid. Reason: DelaySeconds must be >= 0 and <= 900."
    late = {"Code": "InvalidParameterValue"}
    assert failed == [
        {"n": 2, "Id": "e1", **late, "Message": text.format(-1)},
        {"n": 4, "Id": "e3", **late, "Message": text.format(901)},
    ]
    before = {"Id": "e9", "Code": "Other"}
    answer = {"Successful": [{"Id": "e0"}, {"Id": "e1"}], "Failed": [before, {"Id": "e3", "Code": "from the stub"}]}
    limits.fail_entries("sqs", answer, failed)
    assert answer == {
        "Successful": [{"Id": "e0"}],
        "Failed": [
            before,
            {"Id": "e1", "SenderFault": True, **late, "Message": text.format(-1)},
            {"Id": "e3", "SenderFault": True, **late, "Message": text.format(901)},
        ],
    }
    empty: dict = {}
    limits.fail_entries("sqs", empty, failed[:1])
    assert [f["Id"] for f in empty["Failed"]] == ["e1"] and "Successful" not in empty
    assert limits.failed_entries("sqs", "SendMessage", {"DelaySeconds": 901}) == []


def test_events_that_fail_alone_keep_their_place_in_the_answer():
    entries = [{"Detail": d} for d in ("{}", "[1]", '{"a": 1}', "{", '"text"')] + [{"Source": "no detail"}]
    failed = limits.failed_entries("events", "PutEvents", {"Entries": entries})
    malformed = {"Code": "MalformedDetail", "Message": "Detail is malformed."}
    assert failed == [{"n": n, "Id": str(n), **malformed} for n in (1, 3, 4)]
    said = {"ErrorCode": "MalformedDetail", "ErrorMessage": "Detail is malformed."}
    answer = {"FailedEntryCount": 1, "Entries": [{"EventId": "0"}, {"EventId": "1"}, {"ErrorCode": "Throttled"}]}
    limits.fail_entries("events", answer, failed)
    assert answer == {
        "FailedEntryCount": 4,
        "Entries": [{"EventId": "0"}, said, {"ErrorCode": "Throttled"}, said, said],
    }
    bare: dict = {}
    limits.fail_entries("events", bare, failed[:1])
    assert bare == {"FailedEntryCount": 1, "Entries": [{}, said]}


def test_the_numbers_aws_lowers():
    assert limits.caps("s3", "ListObjectsV2") == {"MaxKeys": 1000}
    assert limits.caps("s3", "ListParts") == {"MaxParts": 1000}
    assert limits.caps("s3", "GetObject") == {}
    assert limits.check("s3", "ListObjectsV2", {"MaxKeys": 5000}) is None  # no error


def test_every_row_is_in_one_group():
    groups = [r for effect in ("refuse", "entry", "cap") for rows in limits.rows(effect).values() for r in rows]
    assert len(groups) == len(limits.table()) and limits.rows() == limits.rows("refuse")


@pytest.mark.parametrize(
    "service, operation, rule, request_, measured",
    [
        ("dynamodb", "BatchWriteItem", "sum_count", {"RequestItems": {"a": [1, 2], "b": [3]}}, ("", 3)),
        ("dynamodb", "UpdateItem", "bytes", {"Key": item(3)}, ("", 5)),
        ("dynamodb", "PutItem", "empty", {"Item": item(3)}, ("", 0)),
        ("events", "PutEvents", "sum_bytes", {"Entries": [{"Source": "abc"}]}, ("", 3)),
        ("sqs", "DeleteMessageBatch", "empty", {"Entries": [1]}, ("", 0)),
        ("sqs", "DeleteMessageBatch", "copies", {"Entries": [{"Id": "a"}, {"Id": "b"}, {"Id": "b"}]}, ("b", 2)),
    ],
)
def test_a_rule_about_the_whole_request_counts_once_and_names_no_table(service, operation, rule, request_, measured):
    row = next(r for r in limits.rows()[(service, operation)] if r["rule"] == rule)
    assert list(limits._measured(row, request_)) == [measured]


def test_a_path_through_a_list_keeps_the_name_of_the_table():
    assert list(limits._nodes({"a": {"t": [1, 2]}}, ["a", "*", "[]"])) == [("t", 1), ("t", 2)]


# --- after the review: what moto gets, whose switch counts, values with no type or two --------------------------------


def test_moto_gets_a_refused_entry_with_a_value_it_refuses_and_the_others_as_they_are():
    good, bad = {"Id": "a", "DelaySeconds": 900}, {"Id": "b", "DelaySeconds": -1, "MessageBody": "x"}
    request = {"QueueUrl": "q", "Entries": [good, bad, {"Id": "c"}, "no entry"]}
    limits.for_moto("sqs", "SendMessageBatch", request)
    assert request["Entries"] == [good, {**bad, "DelaySeconds": 901}, {"Id": "c"}, "no entry"]
    assert bad["DelaySeconds"] == -1  # the caller's own entry
    events = {"Entries": [{"Detail": "[]"}, {"Detail": "{}"}, {"Detail": 5}]}  # 5: botocore refuses it later
    limits.for_moto("events", "PutEvents", events)
    assert events == {"Entries": [{"Detail": "not JSON"}, {"Detail": "{}"}, {"Detail": 5}]}
    for odd in ({}, {"Entries": "text"}):
        before = dict(odd)
        limits.for_moto("events", "PutEvents", odd)
        assert odd == before
    limits.for_moto("s3", "GetObject", {})
    assert limits.failed_entries("sqs", "SendMessageBatch", {"Entries": [{"Id": "a", "DelaySeconds": "5"}]}) == []


def test_the_failed_list_of_moto_says_the_value_the_code_sent():
    answer = {"Failed": [{"Id": "a", "Message": "moto a"}, {"Id": "b", "Message": "moto b"}]}
    limits.reword(answer, [{"Id": "b", "Message": "ours"}])
    assert [f["Message"] for f in answer["Failed"]] == ["moto a", "ours"]
    limits.reword(events := {"Entries": []}, [{"Id": "0", "Message": "ours"}])
    assert events == {"Entries": []}


def test_the_innermost_switch_is_in_force_and_none_means_on():
    class Mock:
        def __init__(self, switch):
            self.limits = switch

    def force(*switches):
        return limits.in_force([Mock(s) for s in switches])

    assert force() is True and force(None) is True
    assert force(False, True) is True and force(True, False) is False
    assert force(False, None) is False and force("warn", None, None) == "warn"


def test_the_own_limit_is_asked_for_the_topic_or_the_target():
    def raised(arn):
        return {"arn:big": 300000}.get(arn)

    for field in ("TopicArn", "TargetArn"):
        request = {field: "arn:big", "Message": "x" * 300000}
        assert limits.check("sns", "Publish", request, raised) is None
        assert limits.check("sns", "Publish", {**request, "Message": "x" * 300001}, raised)
    both = {"TopicArn": "arn:big", "TargetArn": "arn:other", "Message": "x" * 300000}
    assert limits.check("sns", "Publish", both, raised) is None


def test_a_value_with_no_type_or_two_is_counted_as_it_is():
    assert limits.item_size({"v": {}}) == 1
    assert limits.item_size({"v": {"BOOL": True, "NULL": True}}) == 3
    assert limits.item_size({"v": {"S": "abc", "L": [{"S": "d"}]}}) == 1 + 3 + 3 + 1 + 1
    assert limits.item_size({"v": {"N": "7", "M": {"k": {}}}}) == 1 + 2 + 3 + 1 + 1
    assert limits.item_size({"v": {"M": {}, "S": "ab"}}) == 1 + 3 + 2
    message = "1 validation error detected: One or more parameter values were invalid: An %s set  may not be empty"
    assert text("dynamodb", "PutItem", {"Item": {"v": {"S": "a", "SS": []}}}) == message % "string"
