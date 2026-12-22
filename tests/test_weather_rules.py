"""Weather (design G), rule by rule: where each effect may strike and where never, what it leaves alone, and what the
counts and stubs of a test see of it."""

import asyncio
import itertools
import json
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import pytest
import weather_services as shop
from aiobotocore.session import get_session
from botocore.config import Config
from botocore.exceptions import ClientError
from test_weather import MOTO, R, answers, flow, queue, region, table  # noqa: F401 - region is a fixture

from mockkit import Kit, MockError
from mockkit.moto_backend import setup
from mockkit.weather import Weather, _data, _throttled

GET = {"service": "dynamodb", "operation": "GetItem", "plain": True}
KEY = {"TableName": "t", "Key": {"pk": {"S": "a"}}}


def kit(*effects, moto=(), **options):
    return Kit(moto=list(moto), settle=0, weather=list(effects) or "rough", **{"seed": 1, **options})


def reported(k):
    return [line.partition(":")[0] for line in k.weather.applied]


# -- settings --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("wrong", ["storm", "rough,calm", [], ["duplicates"], 7, {"rough": 1}])
def test_an_unknown_weather_is_refused_and_the_effects_are_named(wrong):
    with pytest.raises(MockError, match="weather is calm, rough, or a list of duplicate, reorder, stale_read"):
        Kit(weather=wrong)
    with pytest.raises(MockError, match="x.json: weather is calm"):
        Kit().load_doc({"weather": wrong}, name="x.json")


@pytest.mark.parametrize("wrong", ["7", 1.5, True])
def test_a_seed_is_a_whole_number(wrong):
    with pytest.raises(MockError, match="seed must be a whole number"):
        Kit(weather="rough", seed=wrong)


def test_the_kits_own_setting_wins_over_a_file_and_the_first_file_over_the_next():
    k = Kit(weather="calm")
    k.load_doc({"weather": "rough"})
    assert k.weather.effects == ()
    k = Kit()
    assert k.weather.effects == ()
    k.load_doc({"weather": ["throttle"]})
    k.load_doc({"weather": "rough"})
    assert (k.weather.effects, k.weather.name) == (("throttle",), "throttle")


def test_the_schema_names_the_same_effects():
    schema = json.loads((Path(__file__).parent.parent / "src/mockkit/schema/mock-file.schema.json").read_text())
    level, names = schema["properties"]["weather"]["anyOf"]
    assert level["enum"] == ["calm", "rough"]
    assert names["items"]["enum"] == [e["name"] for e in _data()["effects"]] == list(Weather("rough").effects)


def test_every_effect_has_a_sentence_of_aws_and_its_page():
    for effect in _data()["effects"]:
        assert effect["aws"] and effect["finds"] and effect["where"]
        assert all(re.match(r"https://(docs\.)?aws\.amazon\.com/", a["source"]) and a["quote"] for a in effect["aws"])


# -- the same weather again ------------------------------------------------------------------------------------------
def rough_reads(seed, node, threads=False):
    k = Kit(settle=0, strict=False, weather=Weather("rough", seed, node=node))
    names = ("GetItem", "Query", "Scan", "DescribeTable", "PutItem", "ListTables")
    k.load_doc({"aws": [{"service": "dynamodb", "operation": n} for n in names]})
    client = shop._client("dynamodb")
    asks = [
        lambda: client.get_item(**KEY),
        lambda: client.query(TableName="t", FilterExpression="a = :a"),
        lambda: client.scan(TableName="t", FilterExpression="a = :a"),
        lambda: client.describe_table(TableName="t"),
        lambda: client.put_item(TableName="t", Item={"pk": {"S": "a"}}),
        lambda: client.list_tables(),
    ]
    with k:
        for _ in range(3):
            if threads:  # different calls at the same time: who comes first does not matter
                running = [threading.Thread(target=ask) for ask in asks]
                for t in running:
                    t.start()
                for t in running:
                    t.join()
            else:
                for ask in asks:
                    ask()
    return k.weather.applied


def test_the_seed_and_the_test_decide_and_nothing_else():
    first = rough_reads(7, "tests/test_a.py::test_x")
    assert first == rough_reads(7, "tests/test_a.py::test_x")
    assert sorted(first) == sorted(rough_reads(7, "tests/test_a.py::test_x", threads=True))
    others = [rough_reads(s, "tests/test_a.py::test_x") for s in range(8, 12)]
    others += [rough_reads(7, f"tests/test_a.py::test_{n}") for n in "yz"]
    assert any(o != first for o in others)


def test_the_report_says_what_was_done_and_how_to_get_it_again():
    k = Kit(settle=0, weather=Weather("rough", 7, node="tests/test_a.py::test_x[a b]"))
    assert k.weather.report().startswith("weather rough, seed 7; applied: nothing, so the weather is not the reason\n")
    with k:
        k.load_doc({"aws": [{**GET, "response": {}}]})
        for _ in range(3):
            shop._client("dynamodb").get_item(**KEY)
    assert k.weather.report().splitlines() == [
        "weather rough, seed 7; applied:",
        "  throttle: dynamodb.GetItem got ProvisionedThroughputExceededException; the SDK tried again",
        'again: pytest "tests/test_a.py::test_x[a b]" --mockkit-weather=rough --mockkit-seed=7',
    ]


def test_each_effect_strikes_once_for_each_target():
    applied = Counter(rough_reads(3, "x"))
    assert applied and set(applied.values()) == {1}


# -- throttle --------------------------------------------------------------------------------------------------------
ONE_CALL = {
    "dynamodb": ("GetItem", KEY),
    "kinesis": ("PutRecord", {"StreamName": "s", "Data": b"x", "PartitionKey": "p"}),
    "lambda": ("Invoke", {"FunctionName": "f"}),
    "s3": ("GetObject", {"Bucket": "b", "Key": "k"}),
    "sqs": ("SendMessage", {"QueueUrl": shop.URL + "q", "MessageBody": "x"}),
    "ec2": ("DescribeInstances", {}),
    "sns": ("Publish", {"TopicArn": f"arn:aws:sns:{R}:123456789012:t", "Message": "x"}),
    "events": ("PutEvents", {"Entries": [{"Source": "a", "DetailType": "b", "Detail": "{}"}]}),
    "iam": ("ListUsers", {}),
}


def made(service, **config):
    """A client of a session of its own: another test's Organizations client changes the retries of a shared one."""
    return boto3.session.Session(region_name=R).client(service, config=Config(**config))


def test_every_service_with_a_code_of_its_own_is_tried_below():
    assert set(_data()["throttled"]) - {"*"} <= set(ONE_CALL)


@pytest.mark.parametrize("mode", ["legacy", "standard"])
@pytest.mark.parametrize("service", ONE_CALL)
def test_a_client_that_retries_does_not_see_the_throttle_and_one_that_does_not_gets_the_services_error(service, mode):
    operation, params = ONE_CALL[service]
    row = _data()["throttled"].get(service, _data()["throttled"]["*"])
    stub = {"service": service, "operation": operation, "times": 1}
    with kit("throttle") as k:
        k.load_doc({"aws": [stub]})
        client = made(service, retries={"mode": mode})
        client._make_api_call(operation, params)
        k.verify(f"{service}.{operation}")  # one call, as on a calm day
        assert (k.calls[0].attempt, k.calls[0].waited) == (1, 0.0)
    assert k.weather.applied == [f"throttle: {service}.{operation} got {row['code']}; the SDK tried again"]
    with kit("throttle") as k:
        k.load_doc({"aws": [stub]})
        client = made(service, retries={"mode": mode, "total_max_attempts": 1})
        with pytest.raises(ClientError) as e:
            client._make_api_call(operation, params)
        assert e.value.response["Error"] == {
            **e.value.response["Error"],
            "Code": row["code"],
            "Message": row["message"],
        }
        assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == row["status"]
        client._make_api_call(operation, params)  # the code's own second try gets the stub
        k.verify(f"{service}.{operation}")
    assert "this client does not try again" in k.weather.applied[0]


def test_an_operation_that_does_not_declare_the_services_code_gets_the_common_one():
    model = shop._client("dynamodb").meta.service_model
    assert _throttled(model.operation_model("Query"))[0]["code"] == "ProvisionedThroughputExceededException"
    assert _throttled(model.operation_model("ListTables"))[0]["code"] == "ThrottlingException"


@pytest.mark.parametrize("attempts", [5, 1])
def test_a_client_that_lost_a_code_from_its_retry_table_is_still_spared(attempts):
    """An Organizations client changes the retry table botocore keeps for the session: legacy clients made after it do
    not try a 429 again. With retries off the error is the service's own all the same."""
    session = boto3.session.Session(region_name=R)
    session.client("organizations")
    client = session.client("lambda", config=Config(retries={"mode": "legacy", "total_max_attempts": attempts}))
    with kit("throttle", strict=False) as k:
        k.load_doc({"aws": [{"service": "lambda", "operation": "Invoke"}]})
        if attempts == 1:
            with pytest.raises(ClientError, match="TooManyRequestsException"):
                client.invoke(FunctionName="f")
        else:
            client.invoke(FunctionName="f")
        assert len(k.weather.applied) == 1, k.weather.applied


def test_the_retries_a_test_scripts_are_not_used_up_by_the_weather():
    """Four errors are the most a client with default settings survives; the weather's one comes on top."""
    error = {"service": "sns", "operation": "Publish", "error": {"code": "ThrottlingException"}}
    with kit("throttle") as k:
        k.load_doc({"aws": [{**error, "times": 4}, {"service": "sns", "operation": "Publish", "response": {}}]})
        shop._client("sns").publish(TopicArn=f"arn:aws:sns:{R}:123456789012:t", Message="x")
        assert [c.attempt for c in k.calls] == [1, 2, 3, 4, 5]
        assert k.weather.applied


def test_a_client_that_many_tests_share_keeps_its_retries():
    """The standard mode counts its retries per client (500 tokens, 5 for a retry) and gives them back on success."""
    client = boto3.client("dynamodb", region_name=R, config=Config(retries={"mode": "standard"}))
    for _ in range(150):
        with kit("throttle") as k:
            k.load_doc({"aws": [{**GET, "response": {}}]})
            client.get_item(**KEY)
            assert "tried again" in k.weather.applied[0]


@pytest.mark.parametrize("attempts, sees", [(5, None), (1, "ProvisionedThroughputExceededException")])
def test_an_async_client_is_throttled_too(attempts, sees):
    from aiobotocore.config import AioConfig

    async def go():
        config = AioConfig(retries={"total_max_attempts": attempts})
        async with get_session().create_client("dynamodb", region_name=R, config=config) as c:
            try:
                return (await c.get_item(**KEY))["Item"]
            except ClientError as e:
                return e.response["Error"]["Code"]

    with kit("throttle", strict=False) as k:
        k.load_doc({"aws": [{**GET, "response": {"Item": {"pk": "a"}}}]})
        assert asyncio.run(go()) == (sees or {"pk": {"S": "a"}})
        assert len(k.weather.applied) == 1


# -- duplicate and reorder -------------------------------------------------------------------------------------------
SOURCES = {
    "sqs:q": lambda: shop.send_one("q", "x"),
    "sns:t": lambda: shop._client("sns").publish(TopicArn=f"arn:aws:sns:{R}:123456789012:t", Message="x"),
    "events:default/Sold": lambda: shop.emit(["x"]),
    "s3:files": lambda: shop._client("s3").put_object(Bucket="files", Key="k", Body=b"x"),
    "lambda:f": lambda: shop._client("lambda").invoke(FunctionName="f", InvocationType="Event", Payload=b"{}"),
}


def sender(*effects):
    k = kit(*effects)
    answers(k)
    for service, operation in (("s3", "PutObject"), ("lambda", "Invoke")):
        k.load_doc({"aws": [{"service": service, "operation": operation, "lenient": True}]})
    k.answer("events.PutEvents", lambda r: {"Entries": [{"EventId": "e-1"}]}, lenient=True)
    return k


@pytest.mark.parametrize("source", SOURCES)
def test_a_message_of_every_at_least_once_source_can_come_twice(source):
    with sender("duplicate") as k:
        story, events = flow(k), []
        story.on(source, "it is handled", lambda event, context: events.append(event))
        for _ in range(3):
            story.when("it is sent", SOURCES[source])
        assert len(events) == 4
        assert [s.text for s in story.steps].count("it is handled (delivered again)") == 1


def test_a_schedule_can_fire_twice():
    with sender("duplicate") as k:
        story, runs = flow(k), []
        story.on("schedule:nightly", "the report is made", lambda event, context: runs.append(1))
        story.tick("nightly")
        assert len(runs) == 2


@pytest.mark.parametrize("poller", [{}, {"batch_size": 10}])
def test_a_fifo_queue_keeps_its_order_and_gives_each_message_once(poller):
    for seed in range(12):
        k = kit(seed=seed)
        answers(k)
        with k:
            story, got = flow(k), []
            story.on("q.fifo", "it is handled", lambda e, c, g=got: g.extend(r["body"] for r in e["Records"]), **poller)
            with story.when("three are sent"):
                for n in range(3):
                    shop._client("sqs").send_message(
                        QueueUrl=shop.URL + "q.fifo",
                        MessageBody=str(n),
                        MessageGroupId="g",
                        MessageDeduplicationId=str(n),
                    )
            assert got == ["0", "1", "2"]


@pytest.mark.parametrize("delivery, times", [("twice", 2), ("manual", 1), ("after", 2), ("at_once", 2)])
def test_where_the_test_says_how_often_the_weather_does_not(delivery, times):
    with sender("duplicate") as k:
        story, got = flow(k, delivery), []
        story.on("q", "it is handled", lambda event, context: got.append(1))
        story.when("it is sent", shop.send_one, "q", "x")
        if delivery == "manual":
            story.deliver("q")
        assert len(got) == times


def test_a_poller_gets_one_message_of_the_batch_again_and_the_others_not():
    with sender("duplicate") as k:
        story, got = flow(k), []
        story.on("q", "handled", lambda event, context: got.append(len(event["Records"])), batch_size=10)
        with story.when("three are sent"):
            for body in "abc":
                shop.send_one("q", body)
        assert got == [3, 1]


def test_a_failed_message_is_not_duplicated():
    def refuses(event, context):
        raise ValueError("no")

    with sender("duplicate") as k:
        story = flow(k)
        story.on("sns:t", "it is handled", refuses, retries=2, retry_waits=True, dead_letter="lost")
        story.when("it is sent", SOURCES["sns:t"])
        k.clock.advance(minutes=1)
        k.clock.advance(minutes=2)
        assert len(story.dead_letters("lost")) == 1 and k.weather.applied == []


def bodies(k, *sent, source="q", **options):
    story, got = flow(k), []
    story.on(source, "handled", lambda e, c: got.append([shop._bodies(e)]), **options)
    with story.when("they are sent"):
        for body in sent:
            shop.send_one("q", body)
    return [b for (batch,) in got for b in batch]


def test_two_messages_change_places_once_alone_or_in_a_batch():
    for options in ({}, {"batch_size": 10}):
        with sender("reorder") as k:
            assert bodies(k, "a", "b", "c", **options) == ["b", "a", "c"]
        assert reported(k) == ["reorder"]


def test_one_message_or_an_sns_topic_is_never_reordered():
    with sender("reorder") as k:
        assert bodies(k, "a") == ["a"]
        story, got = flow(k), []
        story.on("sns:t", "it is handled", lambda event, context: got.append(event["Records"][0]["Sns"]["Message"]))
        with story.when("two are sent"):
            for text in "ab":
                shop._client("sns").publish(TopicArn=f"arn:aws:sns:{R}:123456789012:t", Message=text)
        assert got == ["a", "b"]
    assert k.weather.applied == []


def test_s3_events_change_places_and_the_sequencer_tells():
    for right, size in ((False, 1), (True, 2)):
        with sender("reorder") as k:
            story, files = flow(k), shop.Files()
            story.on("s3:files", "kept", files.follow_sequencer if right else files.follow)
            with story.when("a file is written twice"):
                for n in (1, 2):
                    shop._client("s3").put_object(Bucket="files", Key="k", Body=b"x" * n)
            assert files.size == size


# -- stale_read ------------------------------------------------------------------------------------------------------
def stale(moto=MOTO):
    return kit("stale_read", moto=moto)


def test_the_first_read_after_a_write_is_old_and_the_next_one_is_not():
    with stale():
        t = table("t", {"pk": "a", "n": 1})
        t.update_item(Key={"pk": "a"}, UpdateExpression="SET n = :n", ExpressionAttributeValues={":n": 2})
        assert [t.get_item(Key={"pk": "a"})["Item"]["n"] for _ in range(3)] == [1, 2, 2]


def test_a_binary_key_is_found_as_well():
    with stale():
        client, item = shop._client("dynamodb"), {"pk": {"B": b"\x00\xff"}}
        with setup():
            client.create_table(
                TableName="t",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "B"}],
                BillingMode="PAY_PER_REQUEST",
            )
        client.put_item(TableName="t", Item=item)
        client.delete_item(TableName="t", Key=item)
        assert "Item" in client.get_item(TableName="t", Key=item)
        assert "Item" not in client.get_item(TableName="t", Key=item)


def test_a_new_item_is_missing_and_a_deleted_one_is_still_there():
    with stale():
        t = table("t")
        t.put_item(Item={"pk": "a"})
        assert "Item" not in t.get_item(Key={"pk": "a"}) and "Item" in t.get_item(Key={"pk": "a"})
    with stale():
        t = table("t", {"pk": "a"})
        t.delete_item(Key={"pk": "a"})
        assert "Item" in t.get_item(Key={"pk": "a"}) and "Item" not in t.get_item(Key={"pk": "a"})


@pytest.mark.parametrize("write", ["batch", "transaction"])
def test_every_kind_of_write_can_be_seen_late_by_every_kind_of_read(write):
    client, item = shop._client("dynamodb"), {"pk": {"S": "a"}, "sk": {"N": "1"}}
    writes = {
        "batch": lambda: client.batch_write_item(RequestItems={"t": [{"PutRequest": {"Item": item}}]}),
        "transaction": lambda: client.transact_write_items(TransactItems=[{"Put": {"TableName": "t", "Item": item}}]),
    }
    query = {"KeyConditionExpression": "pk = :a", "ExpressionAttributeValues": {":a": {"S": "a"}}}
    reads = [
        lambda **c: "Item" in client.get_item(TableName="t", Key=item, **c),
        lambda **c: client.query(TableName="t", **query, **c)["Count"] == 1,
        lambda **c: bool(client.batch_get_item(RequestItems={"t": {"Keys": [item], **c}})["Responses"]["t"]),
    ]
    for read in reads:
        with stale() as k:
            table("t", sort="sk")
            writes[write]()
            assert read(ConsistentRead=True)
            assert not k.weather.applied
            assert [read(), read()] == [False, True]


def test_an_index_is_read_late_as_well():
    with stale():
        client = shop._client("dynamodb")
        with setup():
            client.create_table(
                TableName="t",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("pk", "mail")],
                BillingMode="PAY_PER_REQUEST",
                GlobalSecondaryIndexes=[
                    {
                        "IndexName": "by-mail",
                        "KeySchema": [{"AttributeName": "mail", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ],
            )
        client.put_item(TableName="t", Item={"pk": {"S": "a"}, "mail": {"S": "m"}})
        ask = {"KeyConditionExpression": "mail = :m", "ExpressionAttributeValues": {":m": {"S": "m"}}}
        assert [client.query(TableName="t", IndexName="by-mail", **ask)["Count"] for _ in range(2)] == [0, 1]


def test_a_read_that_does_not_show_the_write_is_no_chance_and_a_second_later_all_see_it():
    with stale() as k:
        t = table("t", {"pk": "a"}, {"pk": "b"})
        t.delete_item(Key={"pk": "a"})
        assert "Item" in t.get_item(Key={"pk": "b"}) and not k.weather.applied
        k.clock.advance(seconds=1)
        assert "Item" not in t.get_item(Key={"pk": "a"}) and not k.weather.applied


def test_a_write_that_was_refused_does_not_hide_the_one_before_it():
    """The check of a conditional write sees the latest item; the read after it need not."""
    with stale():
        t = table("t", {"pk": "a", "n": 1})
        for refused in (False, True):
            try:
                t.update_item(
                    Key={"pk": "a"},
                    UpdateExpression="SET n = :n",
                    ConditionExpression="n <> :n",
                    ExpressionAttributeValues={":n": 2},
                )
            except ClientError:
                assert refused
        assert t.get_item(Key={"pk": "a"})["Item"]["n"] == 1


def test_the_table_itself_is_never_changed_by_a_look_into_the_past():
    with stale() as k:
        t = table("t", {"pk": "a", "n": 1}, {"pk": "b", "n": 1})
        t.delete_item(Key={"pk": "a"})
        assert "Item" in t.get_item(Key={"pk": "a"})
        assert [i["pk"] for i in t.scan()["Items"]] == ["b"]
        assert shop._client("dynamodb").list_tables()["TableNames"] == ["t"]
        assert [c.target for c in k.calls].count("dynamodb.GetItem") == 1  # the look is not a call of the code


def test_a_stub_that_was_answered_late_is_used_once_and_gives_its_answer_the_next_time():
    with stale(()) as k:  # used stubs and `times` are checked at the end of the block
        for n in (1, 2):
            k.load_doc({"aws": [{**GET, "times": 1, "response": {"Item": {"pk": "a", "n": n}}}]})
        k.load_doc({"aws": [{"service": "dynamodb", "operation": "PutItem"}]})
        t = shop._table("t")
        seen = [t.get_item(Key={"pk": "a"})["Item"]["n"]]
        t.put_item(Item={"pk": "a", "n": 2})
        seen.append(t.get_item(Key={"pk": "a"})["Item"]["n"])  # old: a careful caller asks again
        seen.append(t.get_item(Key={"pk": "a"}, ConsistentRead=True)["Item"]["n"])
        assert seen == [1, 1, 2]


# -- partial_batch ---------------------------------------------------------------------------------------------------
def test_batch_writer_sends_the_rest_by_itself():
    for seed in range(5):
        with kit("partial_batch", moto=MOTO, seed=seed) as k:
            t = table("t")
            with t.batch_writer() as batch:
                for n in range(60):
                    batch.put_item(Item={"pk": str(n)})
            assert t.scan()["Count"] == 60 and reported(k) == ["partial_batch"]


def test_a_batch_of_one_has_no_part():
    with kit("partial_batch", moto=MOTO) as k:
        items = table("items")
        shop.save(["a"], resend=False)
        assert items.scan()["Count"] == 1 and not k.weather.applied


def test_a_fifo_batch_is_done_in_full():
    """Code that sends the rest again could not keep the order of the group."""
    done = [{"Id": i, "MessageId": f"m-{i}", "MD5OfMessageBody": "x"} for i in "ab"]
    with kit("partial_batch") as k:
        k.load_doc({"aws": [{"service": "sqs", "operation": "SendMessageBatch", "response": {"Successful": done}}]})
        entries = [{"Id": i, "MessageBody": i, "MessageGroupId": "g"} for i in "ab"]
        answer = shop._client("sqs").send_message_batch(QueueUrl=shop.URL + "q.fifo", Entries=entries)
        assert len(answer["Successful"]) == 2 and not k.weather.applied


def test_each_table_and_a_missing_item_have_their_place_in_what_is_read():
    client = shop._client("dynamodb")
    ask = {"t1": {"Keys": [{"pk": {"S": i}} for i in "abc"]}, "t2": {"Keys": [{"pk": {"S": "x"}}]}}
    found = {"t1": [{"pk": {"S": "a"}}], "t2": [{"pk": {"S": "x"}}]}
    for moto, seed in itertools.product(((), MOTO), range(6)):
        with kit("partial_batch", moto=moto, seed=seed) as k:
            if moto:
                for name, items in found.items():
                    table(name, *({"pk": i["pk"]["S"]} for i in items))
            else:
                stub = {"service": "dynamodb", "operation": "BatchGetItem", "times": 1}
                k.load_doc({"aws": [{**stub, "response": {"Responses": found}}]})
            first = client.batch_get_item(RequestItems=ask)
            assert first["Responses"]["t2"] == found["t2"] and list(first["UnprocessedKeys"]) == ["t1"]
            rest = client.batch_get_item(RequestItems=first["UnprocessedKeys"])
            assert first["Responses"]["t1"] + rest["Responses"]["t1"] == found["t1"]
            assert not rest["UnprocessedKeys"]


def test_what_moto_did_not_do_really_is_not_done():
    with kit("partial_batch", moto=MOTO):
        items = table("items")
        shop.save(["a", "b", "c"], resend=False)
        assert items.scan()["Count"] == 2


def test_the_result_of_each_event_stays_in_its_place():
    entries = [{"Source": "s", "DetailType": "d", "Detail": json.dumps({"n": n})} for n in range(4)]
    for moto in ((), MOTO):
        for seed in range(6):
            with kit("partial_batch", moto=moto, seed=seed) as k:
                if not moto:
                    ids = itertools.count()
                    k.answer(
                        "events.PutEvents",
                        lambda r, i=ids: {"Entries": [{"EventId": f"e{next(i)}"}] * len(r["Entries"])},
                    )
                story, got = flow(k), []
                story.on("events:default/d", "handled", lambda e, c, g=got: g.append(e["detail"]["n"]))
                with story.when("four are sent"):
                    answer = shop._client("events").put_events(Entries=entries)
                (lost,) = [n for n, r in enumerate(answer["Entries"]) if "ErrorCode" in r]
                assert answer["FailedEntryCount"] == 1 and len(answer["Entries"]) == 4
                assert got == [n for n in range(4) if n != lost]


def test_the_rest_may_come_back_among_new_entries_with_another_id():
    def fine(*ids):
        return {"Successful": [{"Id": i, "MessageId": f"m-{i}", "MD5OfMessageBody": "x"} for i in ids]}

    def batch(*entries):
        return [{"Id": i, "MessageBody": b} for i, b in entries]

    send = {"service": "sqs", "operation": "SendMessageBatch", "times": 1}
    with kit("partial_batch") as k:
        k.load_doc(
            {
                "aws": [
                    {**send, "match": {"Entries": batch(("0", "a"), ("1", "b"))}, "response": fine("0", "1")},
                    {**send, "match": {"Entries": batch(("5", "c"))}, "response": fine("5")},
                ]
            }
        )
        sqs, url = shop._client("sqs"), shop.URL + "jobs"
        first = sqs.send_message_batch(QueueUrl=url, Entries=batch(("0", "a"), ("1", "b")))
        (lost,) = [{"0": "a", "1": "b"}[f["Id"]] for f in first["Failed"]]
        assert first["Failed"][0]["SenderFault"] is False and len(first["Successful"]) == 1
        second = sqs.send_message_batch(QueueUrl=url, Entries=batch(("9", lost), ("5", "c")))
        assert {s["Id"] for s in second["Successful"]} == {"5", "9"} and "Failed" not in second


# -- fewer_messages and empty_page -----------------------------------------------------------------------------------
def test_an_empty_queue_is_no_chance_and_one_message_is_all_a_caller_asked_for():
    with kit("fewer_messages", moto=MOTO) as k:
        queue()
        sqs, url = shop._client("sqs"), shop.URL + "jobs"
        assert "Messages" not in sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10)
        shop.send(list("abc"))
        assert len(sqs.receive_message(QueueUrl=url)["Messages"]) == 1 and not k.weather.applied
        assert len(sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10)["Messages"]) == 1
        assert k.weather.applied == ["fewer_messages: sqs.ReceiveMessage on jobs gave 1 message, 10 were asked for"]


def test_the_rest_of_a_stubs_messages_comes_next_and_never_more_than_asked():
    got = [{"Body": b, "ReceiptHandle": b} for b in "abcd"]
    with kit("fewer_messages") as k:
        receive = {"service": "sqs", "operation": "ReceiveMessage", "times": 1}
        k.load_doc({"aws": [{**receive, "response": {"Messages": got}}, receive]})
        sqs, sizes = shop._client("sqs"), []
        for most in (10, 2, 10, 10):
            answer = sqs.receive_message(QueueUrl=shop.URL + "jobs", MaxNumberOfMessages=most, WaitTimeSeconds=most)
            sizes.append([m["Body"] for m in answer.get("Messages", [])])
        assert sizes == [["a"], ["b", "c"], ["d"], []]


def test_a_search_without_a_filter_has_no_empty_page():
    with kit("empty_page", moto=MOTO) as k:
        t = table("t", {"pk": "a"})
        assert t.scan()["Count"] == 1 and not k.weather.applied


def test_the_made_up_key_goes_on_where_the_search_was():
    """Also from the middle, with a Limit, and when only the count is asked for."""
    ask = {"TableName": "t", "FilterExpression": "n > :n", "ExpressionAttributeValues": {":n": {"N": "0"}}, "Limit": 1}
    for count in ({}, {"Select": "COUNT"}):
        with kit("empty_page", moto=MOTO) as k:
            table("t", *({"pk": p, "n": 1} for p in "abc"))
            client, pages, more = shop._client("dynamodb"), [], {}
            while True:
                page = client.scan(**ask, **count, **more)
                pages.append(page["Count"])
                assert ("Items" in page) is (not count) or page["Count"]
                if "LastEvaluatedKey" not in page:
                    break
                assert set(page["LastEvaluatedKey"]) == {"pk"}
                more = {"ExclusiveStartKey": page["LastEvaluatedKey"]}
            assert pages[0] == 0 and sum(pages) == 3 and len(k.weather.applied) == 1


def rows(k, moto, *names):
    """A table of these rows in moto, or stubs that answer a scan of it once."""
    if moto:
        table("t", *({"pk": n, "n": 1} for n in names))
        return
    items = [{"pk": {"S": n}, "n": {"N": "1"}} for n in names]
    scan = {"service": "dynamodb", "operation": "Scan", "times": 1}
    k.load_doc({"aws": [{**scan, "response": {"Items": items, "Count": len(items), "ScannedCount": len(items)}}]})


SCAN = {"TableName": "t", "FilterExpression": "n > :n", "ExpressionAttributeValues": {":n": {"N": "0"}}}


@pytest.mark.parametrize("moto", [MOTO, ()], ids=["moto", "stubs"])
def test_the_made_up_key_gives_the_same_page_every_time(moto):
    with kit("empty_page", moto=moto) as k:
        rows(k, moto, "a", "b", "c")
        scan = shop._client("dynamodb").scan
        key = scan(**SCAN)["LastEvaluatedKey"]
        assert [scan(**SCAN, ExclusiveStartKey=key)["Count"] for _ in range(3)] == [3, 3, 3]


@pytest.mark.parametrize("moto", [MOTO, ()], ids=["moto", "stubs"])
@pytest.mark.parametrize("size", [{}, {"PageSize": 10}])
def test_a_paginator_that_goes_on_from_its_token_loses_no_item(moto, size):
    """`StartingToken` holds the key of the page it stopped in, and asks for that page a second time."""
    for most in (1, 2, 3):
        with kit("empty_page", moto=moto) as k:
            rows(k, moto, "a", "b", "c", "d")
            pages, seen, token = shop._client("dynamodb").get_paginator("scan"), [], None
            while True:
                config = {"MaxItems": most, **size, **({"StartingToken": token} if token else {})}
                got = pages.paginate(**SCAN, PaginationConfig=config).build_full_result()
                seen += [i["pk"]["S"] for i in got["Items"]]
                token = got.get("NextToken")
                if token is None:
                    break
            assert sorted(seen) == ["a", "b", "c", "d"] and k.weather.applied


def test_a_page_that_really_ends_at_an_item_is_not_taken_for_the_made_up_one():
    """Numbers, text and binary, also a number too large for a small step."""
    for kind, values in {"S": ["1", "a"], "N": ["1", "9" * 38], "B": [b"1", b"a"]}.items():
        with kit("empty_page", moto=MOTO):
            client = shop._client("dynamodb")
            with setup():
                client.create_table(
                    TableName="t",
                    KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                    AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": kind}],
                    BillingMode="PAY_PER_REQUEST",
                )
                for v in values:
                    client.put_item(TableName="t", Item={"pk": {kind: v}, "n": {"N": "1"}})
            key = client.scan(**SCAN, Limit=1)["LastEvaluatedKey"]
            assert key["pk"][kind] not in values and list(key["pk"]) == [kind]
            seen, more = [], {"ExclusiveStartKey": key}
            while more:
                page = client.scan(**SCAN, Limit=1, **more)
                seen += [i["pk"][kind] for i in page["Items"]]
                more = {"ExclusiveStartKey": page["LastEvaluatedKey"]} if "LastEvaluatedKey" in page else {}
                assert len(seen) <= 2
            assert sorted(seen) == sorted(values)


# -- what the report says ----------------------------------------------------------------------------------------------
def test_a_routed_message_is_told_by_what_its_sender_wrote():
    event = {"version": "0", "id": "x" * 40, "detail-type": "Paid", "account": "1", "detail": {"order": "o-1"}}
    s3 = {"eventName": "ObjectCreated:Put", "s3": {"bucket": {"name": "files"}, "object": {"key": "in/a.csv"}}}
    envelope = {"Type": "Notification", "MessageId": "x" * 40, "TopicArn": "y" * 90, "Message": "order o-1"}
    of_s3 = {"Records": [{"eventVersion": "2.7", "awsRegion": R, **s3}]}
    said = {
        json.dumps(event): 'Paid {"order": "o-1"}',
        json.dumps(envelope, indent=2): "order o-1",
        json.dumps(of_s3): "ObjectCreated:Put files/in/a.csv",
        json.dumps({**envelope, "Message": json.dumps(of_s3)}): "ObjectCreated:Put files/in/a.csv",
        json.dumps({"order": "o-1"}): '{"order": "o-1"}',
        '["o-1"]': '["o-1"]',
        "o-1": "o-1",
    }
    for body, told in said.items():
        with sender("duplicate") as k:
            bodies(k, body)
            assert k.weather.applied == [f"duplicate: sqs:q: {told}"]
        with sender("reorder") as k:
            bodies(k, "first", body)
            assert k.weather.applied == [f"reorder: sqs:q: {told} before first"]


# -- what is left alone ----------------------------------------------------------------------------------------------
def test_given_and_then_have_calm_weather():
    with kit(moto=MOTO) as k:
        t, story = table("t"), flow(k)
        story.given("an order", run=lambda: t.put_item(Item={"pk": "a"}))
        with story.then("it is there"):
            assert "Item" in t.get_item(Key={"pk": "a"})
        assert not k.weather.applied


def test_a_then_may_look_through_the_threads_of_the_code():
    """One flag for all threads: the pool of the service was made in the When, and the Then reads with it."""
    with kit(moto=MOTO) as k, ThreadPoolExecutor(2) as pool:
        t, story = table("t"), flow(k)
        story.when("an order is stored", lambda: pool.submit(t.put_item, Item={"pk": "a"}).result())
        before = list(k.weather.applied)
        with story.then("it is there"):
            assert "Item" in pool.submit(t.get_item, Key={"pk": "a"}).result()
        assert k.weather.applied == before


def test_a_calm_kit_has_no_weather():
    k = Kit(settle=0)
    k.load_doc({"aws": [{**GET, "response": {}}]})
    with k:
        shop._client("dynamodb").get_item(**KEY)
    assert k.weather.applied == [] and k.weather.name == "calm"


def test_a_recording_is_made_in_calm_weather():
    from moto import mock_aws

    with mock_aws(), Kit(record=True, weather="rough", settle=0) as k:  # moto stands for AWS
        items = table("items")
        shop.save(["a", "b", "c"], resend=False)
        assert items.scan()["Count"] == 3 and k.weather.applied == []


def test_a_presigned_url_is_no_call():
    with kit("throttle") as k:
        k.load_doc({"aws": [{"service": "s3", "operation": "GetObject"}]})
        s3 = shop._client("s3")
        s3.generate_presigned_url("get_object", Params={"Bucket": "b", "Key": "k"})
        s3.get_object(Bucket="b", Key="k")
        assert len(k.weather.applied) == 1
