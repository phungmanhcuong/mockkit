"""What each kind of rule in mockkit.limits counts: sizes of DynamoDB items, sums over a batch, one item or Id twice,
rules for one value of another field. No client and no moto, so mutation testing can run them often."""

import pytest
from limit_calls import ATTRIBUTE, KB400, MIB, item, put

from mockkit import limits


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


def test_a_lambda_payload_has_the_limit_of_its_invocation_type():
    def invoke(size, **more):
        got = limits.check("lambda", "Invoke", {"FunctionName": "f", "Payload": b"x" * size, **more})
        return got and (got["code"], got["status"], got["message"])

    error = ("RequestTooLargeException", 413, "Request must be smaller than %d bytes for the InvokeFunction operation")
    assert invoke(2 * MIB) is None and invoke(2 * MIB, InvocationType="RequestResponse") is None
    assert invoke(6 * MIB + 1, InvocationType="RequestResponse") == (*error[:2], error[2] % (6 * MIB))
    assert invoke(MIB + 1, InvocationType="Event") == (*error[:2], error[2] % MIB)
    assert invoke(7 * MIB, InvocationType="DryRun") is None  # no documented limit


def test_part_numbers_start_at_one():
    assert (
        text("s3", "UploadPart", {"PartNumber": 0}) == "Part number must be an integer between 1 and 10000, inclusive"
    )
    assert text("s3", "UploadPart", {"PartNumber": 1}) is None
