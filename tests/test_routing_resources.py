"""Roadmap 4.3, gap B7: tables with indexes, queue attributes, subscriptions, rules and notifications, made by the kit's
helpers and by a mock file's `resources`."""

import json
from pathlib import Path

import boto3
import jsonschema
import pytest
from boto3.dynamodb.conditions import Key
from router_helper import R, Routes

from mockkit import Kit, MockError

SCHEMA = Path(__file__).parents[1] / "src/mockkit/schema/mock-file.schema.json"
ITEMS = [{"pk": "o-1", "status": "paid", "day": 3}, {"pk": "o-2", "status": "new", "day": 1}, {"pk": "o-3"}]


# -- the helpers -----------------------------------------------------------------------------------------------------
def test_a_table_with_indexes_a_ttl_and_a_stream():
    with Kit(strict=False, settle=0, moto=["dynamodb"]) as kit:
        gsi = {"by-status": {"key": "status", "sort": "day"}}
        t = kit.table("orders", *ITEMS, sort=None, region=R, gsi=gsi, ttl="expires", stream=True)
        found = t.query(IndexName="by-status", KeyConditionExpression=Key("status").eq("paid") & Key("day").gt(2))
        assert [i["pk"] for i in found["Items"]] == ["o-1"]
        ttl = t.meta.client.describe_time_to_live(TableName="orders")["TimeToLiveDescription"]
        assert ttl == {"TimeToLiveStatus": "ENABLED", "AttributeName": "expires"}
        assert t.stream_specification["StreamEnabled"]
        days = kit.table("days", {"pk": "a", "sk": "1", "day": 5}, sort="sk", region=R, lsi={"by-day": {"sort": "day"}})
        assert days.query(IndexName="by-day", KeyConditionExpression=Key("pk").eq("a") & Key("day").eq(5))["Count"] == 1
        for bad in ({"gsi": {"x": {"sort": "day"}}}, {"lsi": {"x": {"key": "day", "sort": "d"}}}):
            with pytest.raises(MockError, match="must be like"):
                kit.table("bad", region=R, **bad)


def test_the_attributes_of_a_queue_hold_in_the_flow():
    def fails(event, context):
        raise RuntimeError("boom")

    with Routes() as f:
        url = f.kit.queue("pack", R, visibility_timeout=30, dead_letter="pack-dead", max_receive_count=2)
        f.on("pack", handler=fails, batch_size=1)
        f.when(lambda: f.client("sqs").send_message(QueueUrl=url, MessageBody="a"))
        assert len(f.seen) == 1  # hidden for 30 seconds
        f.kit.clock.advance(seconds=30)
        assert len(f.seen) == 2
        assert f.story.dead_letters("pack-dead") == ["a"]
        late = f.kit.queue("late", R, delay_seconds=60)
        f.on("late", "late")
        f.when(lambda: f.client("sqs").send_message(QueueUrl=late, MessageBody="b"))
        assert len(f.seen) == 2
        f.kit.clock.advance(seconds=60)
        assert f.seen[-1][0] == "late"
        fifo = f.kit.queue("q.fifo", R, content_based_deduplication=True)
        f.client("sqs").send_message(QueueUrl=fifo, MessageBody="c", MessageGroupId="g")  # moto wants an id otherwise


@pytest.mark.parametrize(
    "name, options, message",
    [
        ("a", {"dead_letter": "b"}, "go together"),
        ("a", {"max_receive_count": 2}, "go together"),
        ("a", {"dead_letter": "b.fifo", "max_receive_count": 2}, "FIFO dead-letter queue"),
        ("a", {"dead_letter": "b", "max_receive_count": 0}, "at least 1"),
        ("a", {"content_based_deduplication": True}, "ends in .fifo"),
        ("a", {"delay_seconds": 901}, "0 to 900"),
        ("a", {"visibility_timeout": 43201}, "0 to 43200"),
    ],
)
def test_a_queue_aws_would_refuse(name, options, message):
    with Kit(strict=False, settle=0, moto=["sqs"]) as kit, pytest.raises(ValueError, match=message):
        kit.queue(name, R, **options)


def test_a_subscription_a_rule_and_a_notification_from_the_helpers():
    with Routes() as f:
        kit = f.kit
        kit.topic("orders", R)
        kit.bucket("files", R)
        for q in ("pack", "raw", "scan"):
            kit.queue(q, R)
        made = kit.subscription("orders", "pack", filter_policy={"kind": ["order"]}, region=R)
        assert made.startswith(f"arn:aws:sns:{R}:123456789012:orders:")
        body = {"filter_policy": {"id": [1]}, "filter_scope": "body"}
        kit.subscription("orders", "sqs:raw", raw=True, region=R, **body)
        kit.subscription("orders", "lambda:mailer", region=R)
        assert kit.rule("placed", {"source": ["shop"]}, ["pack", "lambda:react"], bus="shop", region=R) == "placed"
        kit.rule("off", {"source": ["shop"]}, "raw", bus="shop", enabled=False, region=R)
        kit.notification("files", "scan", prefix="in/", suffix=".pdf", region=R)
        kit.notification("files", "lambda:index", events=["ObjectRemoved:*"], region=R)  # the first one stays
        for q in ("pack", "raw", "scan"):
            f.on(q, q)
        f.on("sns:orders", "mailer")
        f.on("events:shop", "react")
        f.on("s3:files", "index")
        f.publish('{"id": 1}', kind="order")
        f.publish('{"id": 2}', kind="refund")
        assert [n for n, _ in f.seen] == ["mailer", "pack", "raw", "mailer"]
        f.seen.clear()
        f.put_events({"EventBusName": "shop"})
        assert [n for n, _ in f.seen] == ["react", "pack"]
        f.seen.clear()
        f.put_object("in/a.pdf", "in/a.txt")
        f.when(lambda: f.client("s3").delete_object(Bucket="files", Key="in/a.pdf"))
        assert [n for n, _ in f.seen] == ["scan", "index"]  # and no s3:TestEvent: that was before the test


def test_a_helper_that_names_something_that_is_not_there():
    with Kit(strict=False, settle=0, moto=["sns", "sqs", "s3", "events"]) as kit:
        kit.topic("orders", R)
        kit.queue("pack", R)
        kit.queue("pack.fifo", R)
        kit.bucket("files", R)
        with pytest.raises(MockError, match="no queue 'pakc' in eu-west-1: make it first"):
            kit.subscription("orders", "pakc", region=R)
        with pytest.raises(MockError, match="no topic 'news'"):
            kit.subscription("news", "pack", region=R)
        with pytest.raises(MockError, match="'http:x': use a queue name, or one of sqs:name, lambda:name"):
            kit.rule("r", {"source": ["a"]}, "http:x", region=R)
        with pytest.raises(ValueError, match="raw delivery is for a queue"):
            kit.subscription("orders", "lambda:f", raw=True, region=R)
        with pytest.raises(ValueError, match="filter_scope is one of attributes, body"):
            kit.subscription("orders", "pack", filter_scope="text", region=R)
        with pytest.raises(ValueError, match="the pattern is empty"):
            kit.rule("r", {}, "pack", region=R)
        with pytest.raises(ValueError, match="names no target"):
            kit.rule("r", {"source": ["a"]}, [], region=R)
        with pytest.raises(ValueError, match="needs a MessageGroupId"):
            kit.rule("r", {"source": ["a"]}, "pack.fifo", region=R)
        with pytest.raises(ValueError, match="S3 does not send to a FIFO queue"):
            kit.notification("files", "pack.fifo", region=R)
    with Kit(strict=False, settle=0, moto=["sqs"]) as kit, pytest.raises(MockError, match="needs moto for sns"):
        kit.subscription("orders", "pack")


# -- the mock file ---------------------------------------------------------------------------------------------------
DOC = {
    "env": {"AWS_DEFAULT_REGION": R},
    "resources": {
        "tables": {
            "orders": {
                "gsi": {"by-status": {"key": "status"}},
                "ttl": "expires",
                "stream": True,
                "items": [{"pk": "o-1", "status": "paid"}],
            },
            "days": {"sort": "sk", "lsi": {"by-day": {"sort": "day"}}, "stream": "KEYS_ONLY"},
        },
        "queues": [
            {"name": "pack", "dead_letter": "pack-dead", "max_receive_count": 3, "delay_seconds": 5},
            "pack-dead",
            {"name": "q.fifo", "content_based_deduplication": True, "visibility_timeout": 60},
        ],
        "topics": ["orders"],
        "buckets": {"files": {"in/old.pdf": "x"}},
        "subscriptions": [
            {
                "topic": "orders",
                "to": "pack",
                "filter_policy": {"kind": ["order"]},
                "filter_scope": "body",
                "raw": True,
            },
            {"topic": "orders", "to": "lambda:mailer"},
        ],
        "rules": {
            "placed": {"pattern": {"source": ["shop"]}, "to": ["pack", "lambda:react"], "bus": "shop"},
            "off": {"pattern": {"source": ["shop"]}, "to": "pack", "enabled": False},
        },
        "notifications": [{"bucket": "files", "to": "pack", "events": ["ObjectCreated:*"], "prefix": "in/"}],
    },
}


def test_a_mock_file_declares_all_of_it():
    kit = Kit(strict=False, settle=0)
    kit.load_doc(DOC)
    with kit:
        assert kit.moto == ("dynamodb", "events", "s3", "sns", "sqs")
        client = boto3.client("dynamodb")
        orders = client.describe_table(TableName="orders")["Table"]
        assert [i["IndexName"] for i in orders["GlobalSecondaryIndexes"]] == ["by-status"]
        days = client.describe_table(TableName="days")["Table"]
        assert days["StreamSpecification"]["StreamViewType"] == "KEYS_ONLY"
        assert [i["IndexName"] for i in days["LocalSecondaryIndexes"]] == ["by-day"]
        sqs = boto3.client("sqs")
        pack = sqs.get_queue_url(QueueName="pack")["QueueUrl"]
        held = sqs.get_queue_attributes(QueueUrl=pack, AttributeNames=["All"])["Attributes"]
        assert (json.loads(held["RedrivePolicy"])["maxReceiveCount"], held["DelaySeconds"]) == (3, "5")
        assert held["ApproximateNumberOfMessagesDelayed"] == "0"  # neither a test event nor the first object
        sns = boto3.client("sns")
        subs = sns.list_subscriptions()["Subscriptions"]
        assert [s["Protocol"] for s in subs] == ["sqs", "lambda"]
        wanted = sns.get_subscription_attributes(SubscriptionArn=subs[0]["SubscriptionArn"])["Attributes"]
        assert (wanted["FilterPolicyScope"], str(wanted["RawMessageDelivery"]).lower()) == ("MessageBody", "true")
        events = boto3.client("events")
        assert [r["Name"] for r in events.list_rules(EventBusName="shop")["Rules"]] == ["placed"]
        assert events.describe_rule(Name="off")["State"] == "DISABLED"
        config = boto3.client("s3").get_bucket_notification_configuration(Bucket="files")
        assert config["QueueConfigurations"][0]["Filter"]["Key"]["FilterRules"] == [{"Name": "prefix", "Value": "in/"}]


def test_the_schema_knows_the_new_keys():
    schema = json.loads(SCHEMA.read_text())
    jsonschema.validate(DOC, schema, cls=jsonschema.Draft7Validator)
    from mockkit import scene

    resources = schema["properties"]["resources"]["properties"]
    assert set(resources) == set(scene.SERVICES)
    for part, keys in scene.RESOURCE_KEYS.items():
        places = {"region", "account"} if part in ("tables", "queues") else set()  # access.py takes these out first
        assert found_keys(resources[part]) == keys | places, part


def found_keys(node):
    """The keys of the object that has them, inside lists and alternatives."""
    if "properties" in node:
        return set(node["properties"])
    inner = [*node.get("anyOf", []), node.get("items"), node.get("additionalProperties")]
    return next((k for n in inner if isinstance(n, dict) if (k := found_keys(n))), set())


@pytest.mark.parametrize(
    "resources, message",
    [
        ({"queues": [{"name": "a", "delay": 5}]}, r"resources.queues: unknown key\(s\) \['delay'\]"),
        ({"queues": [{"delay_seconds": 5}]}, "a queue needs a name"),
        ({"queues": ["a", {"name": "a"}]}, "queue a is declared twice"),
        ({"tables": {"t": {"index": {}}}}, r"resources.tables.t: unknown key\(s\) \['index'\]"),
        ({"topics": ["t"], "subscriptions": [{"topic": "t"}]}, r"subscriptions\[0\] needs 'to'"),
        ({"subscriptions": [{"topic": "t", "to": "q", "filter": {}}]}, r"unknown key\(s\) \['filter'\]"),
        ({"rules": {"r": {"to": "q"}}}, "resources.rules.r needs 'pattern'"),
        ({"notifications": [{"bucket": "b", "to": "q", "raw": True}]}, r"unknown key\(s\) \['raw'\]"),
    ],
)
def test_a_mistake_in_the_file_is_a_load_error(resources, message):
    with pytest.raises(MockError, match=message):
        Kit(strict=False, settle=0).load_doc({"resources": resources})


@pytest.mark.parametrize(
    "resources, message",
    [
        ({"topics": ["t"], "subscriptions": [{"topic": "t", "to": "q"}]}, "no queue 'q'"),
        ({"queues": ["q"], "subscriptions": [{"topic": "t", "to": "q"}]}, "no topic 't'"),
        ({"queues": [{"name": "q", "dead_letter": "d", "max_receive_count": 1}]}, "no queue 'd'"),
    ],
)
def test_a_name_no_resource_has_is_an_error_when_the_test_starts(resources, message):
    kit = Kit(strict=False, settle=0)
    kit.load_doc({"env": {"AWS_DEFAULT_REGION": R}, "resources": resources})
    with pytest.raises(MockError, match=message):
        kit.__enter__()
