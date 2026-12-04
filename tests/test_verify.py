"""0.5: ideas from Mockito. Lists in any order, lenient stubs, stub names (more sections follow per milestone)."""

import boto3
import pytest
import requests

from mockkit import Kit, MockError

R = "ap-southeast-1"


def ddb():
    return boto3.client("dynamodb", region_name=R)


def put(**item):
    return {"service": "dynamodb", "operation": "PutItem", "response": {}, "match": {"Item": item}}


# -- $unordered ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("sent", [["refund", "customer-initiated"], ["customer-initiated", "refund"]])
def test_a_string_set_matches_in_any_order(sent):
    with Kit() as kit:
        kit.load_doc({"aws": [put(tags={"SS": {"$unordered": ["customer-initiated", "refund"]}})]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": sent}})


@pytest.mark.parametrize("sent", [["refund"], ["refund", "customer-initiated", "vip"], ["refund", "refund"]])
def test_a_missing_extra_or_doubled_item_does_not_match(sent):
    kit = Kit()
    kit.load_doc({"aws": [put(tags={"SS": {"$unordered": ["customer-initiated", "refund"]}})]})
    with pytest.raises(MockError, match=r"\$unordered"), kit:
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": sent}})


def test_plain_unordered_strings_mean_a_string_set():
    with Kit() as kit:
        kit.load_doc({"aws": [{**put(tags={"$unordered": ["b", "a"]}), "plain": True}]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": ["a", "b"]}})


def test_plain_unordered_numbers_mean_a_number_set():
    with Kit() as kit:
        kit.load_doc({"aws": [{**put(sizes={"$unordered": [2, 10]}), "plain": True}]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "sizes": {"NS": ["10", "2"]}})


def test_plain_unordered_strings_do_not_match_a_list():
    """A list (L) keeps its order in DynamoDB; writing one where a set was meant is a bug to catch."""
    kit = Kit()
    kit.load_doc({"aws": [{**put(tags={"$unordered": ["b", "a"]}), "plain": True}]})
    with pytest.raises(MockError), kit:
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"L": [{"S": "a"}, {"S": "b"}]}})


def test_unordered_items_can_be_matchers_and_are_paired_one_to_one():
    """A greedy pairing would give "r-abc" to the regex and then fail; the right pairing exists."""
    with Kit() as kit:
        kit.load_doc({"aws": [put(ids={"SS": {"$unordered": [{"$regex": "^r-"}, "r-abc"]}})]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "ids": {"SS": ["r-abc", "r-def"]}})


def test_unordered_works_for_http_json_bodies():
    stub = {"method": "POST", "path": "/v1/tags", "match": {"json": {"tags": {"$unordered": [1, 2, 3]}}}}
    with Kit() as kit:
        kit.load_doc({"http": [stub]})
        assert requests.post(f"{kit.url}/v1/tags", json={"tags": [3, 1, 2]}, timeout=5).status_code == 200


def test_the_mismatch_names_the_items_that_found_no_partner():
    kit = Kit()
    kit.load_doc({"aws": [put(tags={"SS": {"$unordered": ["customer-initiated", "refund"]}})]})
    with pytest.raises(MockError) as err, kit:
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": ["refund", "vip"]}})
    assert "match.Item.tags.SS: $unordered" in str(err.value)
    assert "'customer-initiated'" in str(err.value) and "'vip'" in str(err.value)


@pytest.mark.parametrize(
    "bad, says",
    [
        ({"$unordered": "a"}, r"`\$unordered` takes a list"),
        ({"SS": {"$unordered": [{"$regex": "^(?P<rid>r-.*)$"}]}}, "named group"),
    ],
)
def test_a_wrong_unordered_fails_when_the_file_loads(bad, says):
    with pytest.raises(MockError, match=says):
        Kit().load_doc({"aws": [put(tags=bad)]})


# -- lenient --------------------------------------------------------------------------------------------------
GET = {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": {"pk": "1"}}}


def test_an_unused_lenient_stub_does_not_fail_the_test():
    with Kit() as kit:
        kit.load_doc({"aws": [{**GET, "lenient": True}]})


def test_an_unused_normal_stub_still_fails_next_to_a_lenient_one():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "lenient": True}, put(pk={"S": "1"})]})
    with pytest.raises(MockError, match=r"unused stub inline#aws\[1\]"):
        with kit:
            pass


def test_lenient_does_not_lift_times():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "lenient": True, "times": 1}]})
    with kit:
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        with pytest.raises(MockError, match="used up"):
            ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})


def test_lenient_must_be_true_or_false():
    with pytest.raises(MockError, match="`lenient` must be true or false"):
        Kit().load_doc({"aws": [{**GET, "lenient": "yes"}]})


# -- names ----------------------------------------------------------------------------------------------------
def test_a_stub_name_appears_in_messages():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "name": "order o-1"}]})
    with pytest.raises(MockError, match=r"unused stub inline#aws\[0\] \(order o-1\)"):
        with kit:
            pass


def test_two_stubs_with_one_name_fail_when_loaded_even_across_aws_and_http():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "name": "pay"}]})
    with pytest.raises(MockError, match="two stubs are named 'pay'"):
        kit.load_doc({"http": [{"method": "POST", "path": "/pay", "name": "pay"}]})


def test_a_name_must_be_a_non_empty_string():
    with pytest.raises(MockError, match="`name` must be a non-empty string"):
        Kit().load_doc({"aws": [{**GET, "name": ""}]})
