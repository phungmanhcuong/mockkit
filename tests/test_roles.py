"""Each function under its own role: `policy=` on story.on, mockkit.invoke and as_role. In a chain whose functions share
one policy one can borrow a permission of another; here the function that lacks a permission is found."""

import json
import os
import threading
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

from mockkit import Kit, MockError
from mockkit.weather import Weather

TABLE, QUEUE = "arn:aws:dynamodb:*:*:table/orders", "arn:aws:sqs:*:*:ship"


def allow(*pairs):
    return {
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": a, "Resource": r} for a, r in pairs],
    }


API = allow(("dynamodb:PutItem", TABLE), ("sqs:SendMessage", QUEUE))
WORKER = allow((["dynamodb:GetItem", "dynamodb:UpdateItem"], TABLE))
SHOP = {"resources": {"tables": {"orders": []}, "queues": ["ship"]}, "env": {"SHIP": "{queue.ship}"}}


def take(event, context):
    boto3.client("dynamodb").put_item(TableName="orders", Item={"pk": {"S": "o-1"}, "status": {"S": "NEW"}})
    boto3.client("sqs").send_message(QueueUrl=os.environ["SHIP"], MessageBody="o-1")


def ship(event, context):
    boto3.client("dynamodb").put_item(TableName="orders", Item={"pk": {"S": "o-1"}, "status": {"S": "SHIPPED"}})


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    (tmp_path / "shop.json").write_text(json.dumps(SHOP))

    def make(**options):
        return Kit("shop.json", base=tmp_path, settle=0, **options)

    return make


def flow(kit):
    from mockkit.story import Story

    return Story(kit, kit.base, kit.base)


def test_a_consumer_cannot_borrow_a_permission_of_the_function_before_it(shop):
    both = {**API, "Statement": API["Statement"] + WORKER["Statement"]}
    with shop(policy=both) as kit:  # one policy for all: the worker writes with the API's permission
        story = flow(kit)
        story.on("ship", "the worker ships", ship)
        story.when("an order comes", kit.invoke, take, {})
        assert kit.items("orders") == [{"pk": "o-1", "status": "SHIPPED"}]
    with shop() as kit:
        story = flow(kit)
        story.on("ship", "the worker ships", ship, policy=WORKER)
        with pytest.raises(ClientError, match="ship is not authorized to perform: dynamodb:PutItem") as e:
            story.when("an order comes", kit.invoke, take, {}, policy=API)
        assert "assumed-role/mockkit-role/ship" in str(e.value)
        assert kit.items("orders") == [{"pk": "o-1", "status": "NEW"}]


def test_a_policy_of_its_own_replaces_the_one_of_the_test(shop):
    with shop(policy=WORKER) as kit:
        with pytest.raises(ClientError, match="not authorized to perform: dynamodb:PutItem"):
            kit.invoke(take, {})
        kit.invoke(take, {}, policy=API)
        with kit.as_role(API, "api"), pytest.raises(ClientError, match="role/api is not .*dynamodb:Scan"):
            boto3.client("dynamodb").scan(TableName="orders")


@pytest.mark.parametrize("delivery", ["after", "at_once"])
def test_the_sender_has_its_own_role_back_when_its_consumer_ran_inside_it(shop, delivery):
    def send_then_write(event, context):
        boto3.client("sqs").send_message(QueueUrl=os.environ["SHIP"], MessageBody="x")
        boto3.client("dynamodb").put_item(TableName="orders", Item={"pk": {"S": "after"}})

    def read(event, context):
        boto3.client("dynamodb").get_item(TableName="orders", Key={"pk": {"S": "x"}})

    with shop() as kit:
        story = flow(kit)
        story.delivery = delivery
        story.on("ship", "reads", read, policy=WORKER, function_name="worker")
        story.when("sends", kit.invoke, send_then_write, {}, policy=API)
        assert kit.items("orders") == [{"pk": "after"}]


def test_a_stream_consumer_has_its_own_role(shop):
    with Kit(moto=["dynamodb"], settle=0) as kit:
        kit.table("orders", stream=True)
        kit.table("copy")
        story = flow(kit)

        def copy(event, context):
            boto3.client("dynamodb").put_item(TableName="copy", Item=event["Records"][0]["dynamodb"]["NewImage"])

        story.on("dynamodb:orders", "copies", copy, policy=WORKER, retries=0, on_failure="lost")
        story.when("a write", lambda: boto3.client("dynamodb").put_item(TableName="orders", Item={"pk": {"S": "1"}}))
        assert kit.items("copy") == []
        assert len(story.dead_letters("lost")) == 1


def test_a_thread_the_function_starts_has_the_functions_role(shop):
    seen = []

    def fan_out(event, context):
        def write():
            try:
                boto3.client("dynamodb").put_item(TableName="orders", Item={"pk": {"S": "t"}})
            except ClientError as e:
                seen.append(e.response["Error"]["Code"])

        t = threading.Thread(target=write)
        t.start()
        t.join()

    with shop() as kit:
        kit.invoke(fan_out, {}, policy=WORKER)
        assert seen == ["AccessDeniedException"]
        kit.invoke(fan_out, {}, policy=API)
        assert len(seen) == 1


def test_functions_that_overlap_leave_neither_their_role_nor_their_environment_behind(shop, monkeypatch):
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    first_in, second_in, first_out = threading.Event(), threading.Event(), threading.Event()
    names = {}

    def handler(event, context):
        if event["n"] == "first":
            first_in.set()
            assert second_in.wait(5)
        else:
            second_in.set()
            assert first_out.wait(5)
        names[event["n"]] = os.environ.get("AWS_LAMBDA_FUNCTION_NAME")  # the first one has ended by now

    weather = Weather(default="calm", test_file=Path(__file__))  # as the pytest plugin does: this file is the test
    with shop(policy=WORKER, weather=weather) as kit:

        def first():
            kit.invoke(handler, {"n": "first"}, function_name="first")
            first_out.set()

        def second():
            assert first_in.wait(5)
            kit.invoke(handler, {"n": "second"}, function_name="second")

        kit.together(first, second)
        assert names["second"] == "second"
        assert "AWS_LAMBDA_FUNCTION_NAME" not in os.environ
        assert not kit.aws.access.in_role
        boto3.client("dynamodb").scan(TableName="orders")  # the test's own call: refused when the role was left on


def test_a_terraform_template_is_filled_in(shop, tmp_path):
    (tmp_path / "role.json").write_text(
        '{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "dynamodb:PutItem", '
        '"Resource": "${orders_arn}"}, {"Effect": "Allow", "Action": "sqs:SendMessage", "Resource": "${ship_arn}"}]}'
    )
    values = {"orders_arn": TABLE, "ship_arn": QUEUE}
    with shop() as kit:
        kit.invoke(take, {}, policy={"file": "role.json", "values": values})
        with pytest.raises(MockError, match=r"role.json: `values` lacks \['ship_arn'\]"):
            kit.invoke(take, {}, policy={"file": "role.json", "values": {"orders_arn": TABLE}})
        with pytest.raises(MockError, match=r"role.json has no \['typo'\]"):
            kit.invoke(take, {}, policy={"file": "role.json", "values": {**values, "typo": "x"}})
        with pytest.raises(MockError, match="lacks"):
            kit.invoke(take, {}, policy="role.json")
        with pytest.raises(MockError, match="a policy file is written"):
            kit.invoke(take, {}, policy={"file": "role.json", "vars": {}})


def test_unused_permissions_names_what_no_call_needed(shop):
    spare = {**API, "Statement": [*API["Statement"], *allow((["s3:GetObject", "dynamodb:Scan"], "*"))["Statement"]]}
    with shop() as kit:
        kit.invoke(take, {}, policy=API)
        assert kit.unused_permissions() == []
        kit.invoke(take, {}, policy=spare, function_name="api")
        assert [u.split(" (")[0] for u in kit.unused_permissions()] == ["api: s3:GetObject", "api: dynamodb:Scan"]
    with shop(policy=WORKER) as kit:
        with kit.as_role():
            boto3.client("dynamodb").get_item(TableName="orders", Key={"pk": {"S": "x"}})
        (left,) = kit.unused_permissions()
        assert left.startswith("the policy of the test: dynamodb:UpdateItem")


def with_test_file(make, **options):
    return make(weather=Weather(default="calm", test_file=Path(__file__)), **options)


def write_in_a_thread(event=None, context=None):
    """A handler written in the test file that writes in a thread of its own; returns the error code, or "written"."""
    said = []

    def write():
        try:
            boto3.client("dynamodb").put_item(TableName="orders", Item={"pk": {"S": "t"}})
            said.append("written")
        except ClientError as e:
            said.append(e.response["Error"]["Code"])

    t = threading.Thread(target=write)
    t.start()
    t.join()
    return said[0]


def test_the_thread_of_a_handler_in_the_test_file_is_not_the_tests_own(shop):
    with with_test_file(shop, policy=WORKER) as kit:
        assert kit.invoke(write_in_a_thread, {}) == "AccessDeniedException"
        with kit.as_role():
            assert write_in_a_thread() == "AccessDeniedException"
            assert kit.together(write_in_a_thread, write_in_a_thread) == ["AccessDeniedException"] * 2
        assert write_in_a_thread() == "written"  # now it is the test's
    with with_test_file(shop) as kit:
        kit.deny("dynamodb:PutItem")
        assert kit.invoke(write_in_a_thread, {}) == "AccessDeniedException"


def test_callers_of_together_have_the_role_of_the_block_they_are_in(shop):
    def put(_):
        boto3.client("dynamodb").put_item(TableName="orders", Item={"pk": {"S": "t"}})

    with with_test_file(shop) as kit:
        kit.together(2, put)
        with kit.as_role(WORKER, "w"), pytest.raises(ClientError, match="PutItem"):
            kit.together(2, put)


def test_a_policy_without_statements_allows_nothing(shop):
    nothing = {"Version": "2012-10-17", "Statement": []}
    with shop() as kit, pytest.raises(ClientError, match="not authorized to perform: dynamodb:PutItem"):
        kit.invoke(take, {}, policy=nothing)
    with shop(policy=nothing) as kit, pytest.raises(ClientError, match="not authorized"):
        kit.invoke(take, {})


def test_the_thread_of_a_consumer_does_not_have_the_role_of_the_waiting_sender(shop):
    said = []
    with shop() as kit:
        story = flow(kit)
        story.delivery = "at_once"
        story.on("ship", "tries to write", lambda e, c: said.append(write_in_a_thread()), policy=WORKER)
        story.when("an order comes", kit.invoke, take, {}, policy=API)
    assert said == ["AccessDeniedException"]


def test_callers_at_the_same_moment_share_one_role_object(shop):
    with shop() as kit:
        kit.together(8, lambda n: kit.invoke(take, {}, policy=json.loads(json.dumps(API))))
        assert len(kit.aws.access.roles) == 1
        assert kit.unused_permissions() == []


def test_what_a_function_sets_itself_stays_when_a_function_inside_it_ends(shop, monkeypatch):
    seen = []

    def outer(event, context):
        os.environ["AWS_REGION"] = "eu-west-1"
        kit.invoke(lambda e, c: seen.append(os.environ["AWS_REGION"]), {}, function_name="inner")
        seen.append(os.environ["AWS_REGION"])

    monkeypatch.setenv("AWS_REGION", "ap-southeast-1")
    with shop() as kit:
        kit.invoke(outer, {})
    assert seen == ["us-east-1", "eu-west-1"] and os.environ["AWS_REGION"] == "ap-southeast-1"
