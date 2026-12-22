"""Roadmap 4.3, design E: a function gets a message when moto's subscription, rule or notification accepts it. moto's
own Lambda (docker) is not started: no function exists in moto here, and moto would say so."""

import json
from datetime import datetime, timezone

import pytest
from router_helper import Routes, arn

from mockkit import MockError


# -- SNS -------------------------------------------------------------------------------------------------------------
def test_a_filter_policy_decides_what_a_subscribed_function_gets():
    with Routes() as f:
        f.topic()
        f.subscribe("lambda", "mailer", FilterPolicy='{"kind": ["order"]}')
        f.on("sns:orders", function_name="mailer")
        f.publish("m1", kind="order")
        f.publish("m2", kind="refund")
        assert [e["Records"][0]["Sns"]["Message"] for e in f.events] == ["m1"]
        assert f.events[0]["Records"][0]["EventSubscriptionArn"].startswith(arn("sns", "orders") + ":")
        with pytest.raises(MockError, match="(?s)no subscription accepted this message.*m2.*refund.*order"):
            f.story.check_flow()


@pytest.mark.parametrize(
    "options, name",
    [({}, "mailer"), ({"function_name": arn("lambda", "mailer")}, "h"), ({"function_name": "mailer"}, "h"), ({}, "h")],
    ids=["handler-name", "arn", "name", "the-only-one"],
)
def test_how_a_consumer_is_tied_to_its_function(options, name):
    with Routes() as f:
        f.topic()
        f.subscribe("lambda", "mailer", FilterPolicy='{"kind": ["order"]}')
        f.on("sns:orders", name, **options)
        f.publish("m", kind="refund")
        assert (f.seen, f.story.dropped("sns:orders")) == ([], ["m"])


def test_two_functions_and_an_unclear_consumer_ask_for_the_name():
    with Routes() as f:
        f.topic()
        for name in ("mailer", "auditor"):
            f.subscribe("lambda", name)
        f.on("sns:orders", "handler")
        with pytest.raises(MockError, match="mailer, auditor.*which one is.*function_name="):
            f.publish("m")


def test_a_function_name_that_is_not_subscribed_is_an_error():
    with Routes() as f:
        f.topic()
        f.subscribe("lambda", "mailer")
        f.on("sns:orders", function_name="maler")
        with pytest.raises(MockError, match="'maler' is none of them"):
            f.publish("m")


def test_a_message_two_functions_get_is_one_waiting_message():
    with Routes(delivery="manual") as f:
        f.topic()
        for name in ("mailer", "auditor"):
            f.subscribe("lambda", name)
            f.on("sns:orders", name, function_name=name)
        f.publish("m")
        f.story.deliver("sns:orders")
        assert [name for name, _ in f.seen] == ["mailer", "auditor"]


def test_a_consumer_without_a_subscription_gets_every_message_as_before():
    """Probe N04: two consumers, no filter policy."""
    with Routes() as f:
        f.topic()
        f.on("sns:orders", "first")
        f.on("sns:orders", "second")
        f.publish("m", kind="refund")
        assert [name for name, _ in f.seen] == ["first", "second"]


# -- EventBridge -----------------------------------------------------------------------------------------------------
def test_a_rules_pattern_decides_what_a_function_gets():
    with Routes() as f:
        pattern = {"source": ["shop"], "detail": {"amount": [{"numeric": [">", 10]}]}}
        f.rule("big", pattern, arn("lambda", "react"))
        f.on("events:default/OrderPlaced", "react")
        when = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
        f.put_events({"Detail": '{"amount": 12}', "Time": when}, {"Detail": '{"amount": 3}'})
        (event,) = f.events
        assert (event["detail"], event["time"], event["region"]) == (
            {"amount": 12},
            "2026-03-04T05:06:07Z",
            "eu-west-1",
        )
        assert set(event) == {
            *("version", "id", "detail-type", "source", "account", "time", "region", "resources", "detail")
        }
        with pytest.raises(MockError) as e:
            f.story.check_flow()
        text = str(e.value)
        assert "no rule matched this event: 'events:default/OrderPlaced'" in text
        assert "source 'shop', detail-type 'OrderPlaced', bus 'default'" in text
        assert "rule 'big' to lambda:react: " + json.dumps(pattern) in text
        assert f.story.dropped("events:default") == ['{"amount": 3}']
        f.story.check_flow()


@pytest.mark.parametrize("target", ["lambda", "sqs"])
def test_a_disabled_rule_and_a_schedule_match_no_event(target):
    with Routes() as f:
        f.queue("react")
        f.rule("off", {"source": ["shop"]}, arn(target, "react"), State="DISABLED")
        f.client("events").put_rule(Name="nightly", ScheduleExpression="rate(1 day)")
        f.client("events").put_targets(Rule="nightly", Targets=[{"Id": "1", "Arn": arn(target, "react")}])
        f.on("react" if target == "sqs" else "events:default", "react")
        f.put_events({})
        assert f.seen == []
        assert f.left_in("react") == []
        with pytest.raises(MockError, match=r"(?s)no rule matched this event.*rule 'off'.*\(disabled\)"):
            f.story.check_flow()


@pytest.mark.parametrize(
    "how, expected",
    [
        ({"Input": '{"fixed": true}'}, {"fixed": True}),
        ({"InputPath": "$.detail"}, {"id": 7}),
        (
            {"InputTransformer": {"InputPathsMap": {"n": "$.detail.id"}, "InputTemplate": '{"order": <n>}'}},
            {"order": 7},
        ),
    ],
    ids=["input", "path", "transformer"],
)
def test_the_target_says_which_part_of_the_event_the_function_gets(how, expected):
    with Routes() as f:
        f.rule("orders", {"source": ["shop"]}, {"Arn": arn("lambda", "react"), **how})
        f.on("events:default", "react")
        f.put_events({"Detail": '{"id": 7}'})
        assert f.events == [expected]


def test_a_custom_bus_has_its_own_rules():
    """Probe E02, with moto: a bus named by ARN and by name, each event to the consumer of its detail type."""
    with Routes() as f:
        f.client("events").create_event_bus(Name="shop-bus")
        f.rule("all", {"source": ["shop", "other-team"]}, arn("lambda", "react"), bus="shop-bus")
        f.on("events:shop-bus", "react")
        bus = f"arn:aws:events:eu-west-1:123456789012:event-bus/shop-bus"  # noqa: F541
        f.put_events({"EventBusName": bus, "DetailType": "A"}, {"EventBusName": "shop-bus", "Source": "other-team"})
        assert [(e["source"], e["detail-type"]) for e in f.events] == [("shop", "A"), ("other-team", "OrderPlaced")]


# -- S3 --------------------------------------------------------------------------------------------------------------
def to_function(name="scan", events=("s3:ObjectCreated:*",), **filters):
    rules = [{"Name": k, "Value": v} for k, v in filters.items()]
    more = {"Filter": {"Key": {"FilterRules": rules}}} if rules else {}
    config = {"Id": f"to-{name}", "LambdaFunctionArn": arn("lambda", name), "Events": list(events), **more}
    return {"LambdaFunctionConfigurations": [config]}


def test_a_notifications_filter_decides_what_a_function_gets():
    with Routes() as f:
        f.bucket()
        f.notify(**to_function(prefix="in/", suffix=".pdf"))
        f.on("s3:files", "scan")
        f.put_object("in/a.pdf", "in/a.txt", "out/a.pdf")
        ((record,),) = [e["Records"] for e in f.events]
        assert (record["s3"]["object"]["key"], record["s3"]["configurationId"]) == ("in/a.pdf", "to-scan")
        f.story.check_flow()  # other keys in the bucket are normal, once the function has had one


def test_a_key_no_notification_matches_fails_while_the_function_still_waits():
    with Routes() as f:
        f.bucket()
        f.notify(**to_function(prefix="in/"))
        f.on("s3:files", "scan")
        f.put_object("incoming/a.pdf")
        with pytest.raises(MockError) as e:
            f.story.check_flow()
        text = str(e.value)
        assert "no notification of the bucket matched this event: 's3:files/incoming/a.pdf'" in text
        assert "s3:ObjectCreated:Put, key 'incoming/a.pdf'" in text
        assert "notification to lambda:scan: s3:ObjectCreated:*, prefix 'in/'" in text
        assert f.story.dropped("s3:files") == ["files/incoming/a.pdf"]
        f.story.check_flow()


def test_the_events_of_a_notification_are_the_ones_it_lists():
    with Routes() as f:
        f.bucket()
        f.notify(**to_function(events=["s3:ObjectRemoved:*"]))
        f.on("s3:files", "scan")
        s3 = f.client("s3")
        f.put_object("a")
        f.when(lambda: s3.delete_object(Bucket="files", Key="a"))
        assert [e["Records"][0]["eventName"] for e in f.events] == ["ObjectRemoved:Delete"]


def test_a_chain_from_a_bucket_over_a_topic_and_a_bus():
    with Routes() as f:
        f.bucket()
        f.topic("files")
        f.queue("scan")
        f.subscribe("sqs", "scan", topic="files")
        f.subscribe("lambda", "index", topic="files")
        f.rule("objects", {"source": ["aws.s3"]}, arn("lambda", "audit"))
        topic = {"TopicArn": arn("sns", "files"), "Events": ["s3:ObjectCreated:*"]}
        f.notify(TopicConfigurations=[topic], EventBridgeConfiguration={})
        f.on("scan", "scan")
        f.on("sns:files", "index")
        f.on("events:default", "audit")
        f.put_object("a.txt")
        got = {name: e for name, e in f.seen}  # the queue's first message is the s3:TestEvent
        assert json.loads(json.loads(got["scan"]["Records"][0]["body"])["Message"])["Records"][0]["eventName"]
        assert json.loads(got["index"]["Records"][0]["Sns"]["Message"])["Records"][0]["s3"]["object"]["key"] == "a.txt"
        assert (got["audit"]["detail-type"], got["audit"]["detail"]["object"]["key"]) == ("Object Created", "a.txt")
        assert got["audit"]["time"] == "1970-01-01T00:00:00Z"


def test_moto_is_as_it_was_after_the_story():
    from moto.events.models import Rule
    from moto.s3 import notifications
    from moto.sns.models import Topic

    before = Topic.publish, Rule.send_to_targets, notifications.send_event
    with Routes() as f:
        f.on("pack")
        assert Topic.publish is not before[0]
    assert (Topic.publish, Rule.send_to_targets, notifications.send_event) == before


def test_a_then_that_fails_shows_the_message_that_was_filtered_away():
    with Routes() as f:
        f.topic()
        f.subscribe("lambda", "mailer", FilterPolicy='{"kind": ["order"]}')
        f.on("sns:orders", "mailer")
        f.publish("m", kind="refund")
        with pytest.raises(AssertionError) as e, f.story.then("Ann is mailed"):
            assert f.seen
    notes = getattr(e.value, "__notes__", None)  # Python 3.11 and later
    assert notes is None or any("no subscription accepted this message" in n for n in notes)
