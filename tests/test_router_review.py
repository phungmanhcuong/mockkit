"""Regressions found by a review of the flows: second deliveries, messages nobody took, functions that are not
subscribed, connections between resources in another Region, and queues with one name in two Regions."""

import json

import pytest
from router_helper import ACCOUNT, R, Routes, arn

from mockkit import Kit, MockError

OTHER = "us-west-2"


def send(f, url, *bodies, **more):
    sqs = f.client("sqs")
    return f.when(lambda: [sqs.send_message(QueueUrl=url, MessageBody=b, **more) for b in bodies])


# -- a second delivery is a second copy in the queue (AWS: "you might get that message copy again when you receive
# messages", https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues-at-least-once-delivery.html)
@pytest.mark.parametrize("options", [{}, {"mode": "poller"}, {"batch_size": 2}], ids=["direct", "poller", "batch"])
@pytest.mark.parametrize("deletes", [False, True], ids=["returns", "deletes-itself"])
@pytest.mark.parametrize("how", ["twice", "manual", "weather"])
def test_the_handle_of_a_second_delivery_works(how, deletes, options):
    handles = []

    def heartbeat(event, context):
        for r in event["Records"]:
            handles.append(r["receiptHandle"])
            handle = {"QueueUrl": url, "ReceiptHandle": r["receiptHandle"]}
            f.client("sqs").change_message_visibility(VisibilityTimeout=60, **handle)
            if deletes:
                f.client("sqs").delete_message(**handle)

    with Routes(delivery="after" if how == "weather" else how) as f:
        if how == "weather":
            f.kit.weather.choose(["duplicate"])
        url = f.queue("pack")
        f.on("pack", handler=heartbeat, **options)
        send(f, url, "a")
        if how == "manual":
            assert f.story.deliver("pack", times=2).error is None
        assert f.bodies == ["a", "a"]
        assert len(set(handles)) == 2
        assert f.left_in("pack") == []
        f.story.check_flow()


@pytest.mark.parametrize("weather", [False, True], ids=["twice", "weather"])
def test_a_second_delivery_that_fails_waits_and_comes_back(weather):
    def charges_once(event, context):
        if len(f.seen) > 1:
            raise RuntimeError("already charged")

    with Routes(delivery="after" if weather else "twice") as f:
        if weather:
            f.kit.weather.choose(["duplicate"])
        url = f.kit.queue("pack", R, visibility_timeout=30)
        f.on("pack", handler=charges_once, mode="poller", max_receive_count=3)
        send(f, url, "a")
        f.when(lambda: f.client("sqs").get_queue_url(QueueName="pack"))
        assert len(f.seen) == 2
        assert f.left_in("pack") == ["a"]
        with pytest.raises(MockError, match="never delivered"):
            f.story.check_flow()
        with pytest.raises(MockError, match="failed 3 times"):
            f.kit.clock.advance(seconds=30)


# -- a message nobody took -------------------------------------------------------------------------------------------
def test_an_event_to_a_bus_without_rules_fails_the_test_also_after_another_one_arrived():
    with Routes() as f:
        f.queue("pack")
        f.client("events").create_event_bus(Name="shop")
        f.rule("paid", {"source": ["shop"]}, arn("sqs", "pack"), bus="shop")
        f.on("pack")
        f.put_events({"EventBusName": "shop", "DetailType": "Paid"}, {"DetailType": "Refunded", "Detail": '{"id": 2}'})
        assert len(f.seen) == 1
        with pytest.raises(MockError) as e:
            f.story.check_flow()
        text = str(e.value)
        assert "no rule matched this event: 'events:default/Refunded'" in text
        assert "events:default has no rule with a target" in text
        assert f.story.dropped("events:default") == ['{"id": 2}']
        f.story.check_flow()


def test_a_wrong_bus_is_named_when_nothing_arrived():
    with Routes() as f:
        f.queue("pack")
        f.client("events").create_event_bus(Name="shop")
        f.rule("paid", {"source": ["shop"]}, arn("sqs", "pack"), bus="shop")
        f.on("pack")
        f.put_events({"DetailType": "Paid"})
        f.story.dropped("events:default")  # says nothing about the queue, whose own bus is another one
        with pytest.raises(MockError, match="no message from 'sqs:pack' reached"):
            f.story.check_flow()


@pytest.mark.parametrize("target", ["sqs", "lambda"])
def test_a_message_to_a_topic_without_subscriptions_fails_the_test(target):
    with Routes() as f:
        f.topic("orders")
        f.topic("order")
        f.queue("pack")
        f.subscribe(target, "pack")
        f.on("pack" if target == "sqs" else "sns:orders", "pack")
        f.publish("m1")
        f.publish("m2", topic="order")
        assert len(f.seen) == 1
        with pytest.raises(MockError, match="(?s)no subscription accepted.*'sns:order' .*m2.*sns:order has no subscr"):
            f.story.check_flow()


def test_a_topic_no_consumer_has_to_do_with_may_have_no_subscription():
    """The code tells the world; the test looks at the publish call itself."""
    with Routes() as f:
        f.topic("news")
        url = f.queue("pack")
        f.on("pack")
        send(f, url, "a")
        f.publish("m", topic="news")
        f.story.check_flow()
        assert f.story.dropped("sns:news") == []


def test_a_topic_without_any_subscription_is_named_when_the_queue_got_nothing():
    with Routes() as f:
        f.topic()
        f.queue("pack")
        f.on("pack")
        f.publish("m")
        with pytest.raises(MockError, match="(?s)no message from 'sqs:pack' reached.*a message went to 'sns:orders'"):
            f.story.check_flow()


# -- functions that are not subscribed -------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["auditor", None], ids=["handler-name", "neither-name"])
@pytest.mark.parametrize("service", ["sns", "events"])
def test_a_handler_whose_function_is_not_subscribed_fails(service, name):
    with Routes() as f:
        f.topic()
        if service == "sns":
            f.subscribe("lambda", "mailer")
        else:
            f.rule("placed", {"source": ["shop"]}, arn("lambda", "mailer"))
        source = "sns:orders" if service == "sns" else "events:default"
        f.on(source, "mailer" if name else "one")
        f.on(source, name or "two")
        with pytest.raises(MockError, match=f"{source}' calls the functions mailer.*function_name="):
            f.publish("m") if service == "sns" else f.put_events({})


def test_one_function_under_two_sources_is_no_other_function():
    with Routes() as f:
        f.rule("all", {"source": ["shop"]}, arn("lambda", "react"))

        def react(event, context):
            f.seen.append(("react", event))

        f.story.on("events:default/A", "A", react)
        f.story.on("events:default/B", "B", react)
        f.put_events({"DetailType": "A"}, {"DetailType": "B"})
        assert [e["detail-type"] for e in f.events] == ["A", "B"]


# -- connections between resources that have a place -----------------------------------------------------------------
def loaded(resources):
    kit = Kit(strict=False, settle=0)
    kit.load_doc({"env": {"AWS_DEFAULT_REGION": R}, "resources": resources})
    return kit


def place(name, region=OTHER, **more):
    return {"name": name, "region": region, **more}


def test_connections_are_made_where_the_topic_and_the_queue_are():
    resources = {
        "queues": [place("jobs"), "near"],
        "topics": [place("news"), "home"],
        "buckets": {"files": {}},
        "subscriptions": [
            {"topic": "news", "to": "jobs"},
            {"topic": "news", "to": "lambda:mailer"},
            {"topic": "home", "to": "jobs", "raw": True},  # SNS delivers to a queue in another Region too
        ],
        "rules": {"placed": {"pattern": {"source": ["shop"]}, "to": ["jobs", "lambda:react"], "bus": "shop"}},
        "notifications": [{"bucket": "files", "to": "jobs"}, {"bucket": "files", "to": "sns:news"}],
    }
    with loaded(resources) as kit:
        f = Routes.__new__(Routes)
        f.kit, f.seen = kit, []
        from pathlib import Path

        import boto3

        from mockkit.story import Story

        f.story = Story(kit, Path("."), Path("."))
        f.on("jobs", "jobs")
        f.on("sns:news", "mailer")
        f.on("events:shop", "react")
        far, near = (lambda s: boto3.client(s, region_name=OTHER)), (lambda s: boto3.client(s, region_name=R))
        f.when(lambda: far("sns").publish(TopicArn=kit.scene.names["topic.news"], Message="m")).value  # noqa: B018
        assert sorted(n for n, _ in f.seen) == ["jobs", "mailer"]
        assert f.seen[0][1]["Records"][0]["EventSubscriptionArn"].split(":")[3] == OTHER
        f.seen.clear()
        f.when(lambda: near("sns").publish(TopicArn=kit.scene.names["topic.home"], Message="h")).value  # noqa: B018
        assert f.bodies == ["h"]
        f.seen.clear()
        entry = {"Source": "shop", "DetailType": "A", "Detail": "{}", "EventBusName": "shop"}
        f.when(lambda: far("events").put_events(Entries=[entry])).value  # noqa: B018
        assert sorted(n for n, _ in f.seen) == ["jobs", "react"]
        f.seen.clear()
        f.when(lambda: far("s3").put_object(Bucket="files", Key="a", Body=b"1")).value  # noqa: B018
        assert sorted(n for n, _ in f.seen) == ["jobs", "jobs", "mailer"]  # the queue gets it from the topic too
        bodies = [json.loads(e["Records"][0]["body"]) for n, e in f.seen if n == "jobs"]
        assert next(b for b in bodies if "Records" in b)["Records"][0]["awsRegion"] == OTHER


def test_connections_between_two_accounts():
    resources = {
        "queues": [{"name": "jobs", "account": "111122223333"}],
        "topics": [{"name": "news", "account": "444455556666"}],
        "subscriptions": [{"topic": "news", "to": "jobs", "raw": True}],
    }
    with loaded(resources) as kit:
        subs = [s for a in backends() for s in a[R].subscriptions.values()]
        assert [(s.topic.arn, s.endpoint) for s in subs] == [
            (f"arn:aws:sns:{R}:444455556666:news", f"arn:aws:sqs:{R}:111122223333:jobs")
        ]
        assert kit.moto == ("sns", "sqs")


def backends():
    from moto.sns.models import sns_backends

    return list(sns_backends.values())


@pytest.mark.parametrize(
    "resources, message",
    [
        (
            {"queues": [place("a"), "b"], "rules": {"r": {"pattern": {"source": ["x"]}, "to": ["a", "b"]}}},
            "rule 'r'.*one Region and account",
        ),
        (
            {
                "queues": [place("a"), "b"],
                "buckets": {"files": {}},
                "notifications": [{"bucket": "files", "to": "a"}, {"bucket": "files", "to": "b"}],
            },
            "bucket 'files'.*one Region and account",
        ),
    ],
    ids=["rule", "bucket"],
)
def test_targets_in_two_places_are_an_error(resources, message):
    with pytest.raises(MockError, match=message):
        loaded(resources).__enter__()


# -- queues with one name --------------------------------------------------------------------------------------------
def two_queues(f, name="pack", **attributes):
    import boto3

    urls = []
    for region in (R, OTHER):
        sqs = boto3.client("sqs", region_name=region)
        urls.append((sqs, sqs.create_queue(QueueName=name, Attributes=attributes)["QueueUrl"]))
    return urls


def queue_arn(region, name="pack"):
    return f"arn:aws:sqs:{region}:{ACCOUNT}:{name}"


def test_a_name_two_regions_have_asks_which_queue():
    with Routes() as f:
        (near, url), _ = two_queues(f)
        f.on("pack")
        with pytest.raises(MockError, match=f"2 queues.*'pack'.*story.on\\('{queue_arn(R)}'"):
            f.when(lambda: near.send_message(QueueUrl=url, MessageBody="a"))


def test_a_consumer_of_one_queue_does_not_get_the_messages_of_its_namesake():
    with Routes(delivery="manual") as f:
        (near, url), (far, other) = two_queues(f)
        f.on(queue_arn(R), "near")
        f.when(lambda: near.send_message(QueueUrl=url, MessageBody="a"))
        f.when(lambda: far.send_message(QueueUrl=other, MessageBody="b"))
        f.story.deliver(queue_arn(R))
        f.when(lambda: None)
        assert (f.bodies, [m.body for m in held(OTHER)]) == (["a"], ["b"])
        f.on(queue_arn(OTHER), "far", batch_size=1)
        f.when(lambda: None)
        f.story.deliver(queue_arn(OTHER))
        assert f.seen[-1][0] == "far"
        assert f.bodies == ["a", "b"]
        with pytest.raises(TypeError, match="already has one"):
            f.on(queue_arn(R))


def held(region):
    from moto.sqs.models import sqs_backends

    return sqs_backends[ACCOUNT][region].queues["pack"]._messages


def test_a_deduplication_id_counts_for_its_own_queue_only():
    with Routes() as f:
        queues = two_queues(f, "pack.fifo", FifoQueue="true")
        for region in (R, OTHER):
            f.on(queue_arn(region, "pack.fifo"), region)
        ids = {"MessageGroupId": "g", "MessageDeduplicationId": "d"}
        f.when(lambda: [sqs.send_message(QueueUrl=u, MessageBody="a", **ids) for sqs, u in queues for _ in range(2)])
        assert [name for name, _ in f.seen] == [R, OTHER]
