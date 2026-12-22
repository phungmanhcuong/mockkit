"""Weather (design G): each effect finds the service with its bug and leaves the correct one alone, with moto and with
stubs; it strikes once, says what it did, and comes again with the same seed."""

import itertools
import json
from pathlib import Path

import pytest
import weather_services as shop
from botocore.exceptions import ClientError

from mockkit import Kit
from mockkit.moto_backend import setup
from mockkit.story import Story

R = "us-east-1"
SEEDS = range(12)
MOTO = ["dynamodb", "sqs", "sns", "events", "s3"]


@pytest.fixture(autouse=True)
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", R)


def flow(kit, delivery="after"):
    story = Story(kit, Path("."), Path("."))
    story.delivery = delivery
    return story


def answers(kit, **ids):
    """Stubs for sending: each message gets its own id."""
    number = itertools.count(1)
    kit.answer("sqs.SendMessage", lambda r: {"MessageId": f"m-{next(number)}"}, lenient=True)
    kit.answer("sns.Publish", lambda r: {"MessageId": f"m-{next(number)}"}, lenient=True)


def table(name, *items, sort=None):
    """As kit.table, with a client that is kept: making one per test is most of the time these tests need."""
    keys = [("pk", "HASH", "S")] + ([(sort, "RANGE", "N")] if sort else [])
    with setup():
        made = shop._dynamodb().create_table(
            TableName=name,
            KeySchema=[{"AttributeName": k, "KeyType": kind} for k, kind, _ in keys],
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": t} for k, _, t in keys],
            BillingMode="PAY_PER_REQUEST",
        )
        for item in items:
            made.put_item(Item=item)
    return made


def queue(name="jobs"):
    with setup():
        shop._client("sqs").create_queue(QueueName=name)


def topic(name):
    with setup():
        return shop._client("sns").create_topic(Name=name)["TopicArn"]


# -- one check per effect: True when the service did its work ---------------------------------------------------------
def paid_once(kit, right):
    answers(kit)
    story, payments = flow(kit), shop.Payments()
    story.on("pay", "a payment is taken", payments.charge_once if right else payments.charge)
    story.when("Ann pays", shop.send_one, "pay", "10")
    return payments.taken == ["10"]


def last_status(kit, right):
    answers(kit)
    story, orders = flow(kit), shop.Orders()
    story.on("status", "the status is kept", orders.follow_versions if right else orders.follow)
    with story.when("an order is paid, then shipped"):
        for version, status in enumerate(("PAID", "SHIPPED"), 1):
            shop.send_one("status", json.dumps({"status": status, "version": version}))
    return orders.status == "SHIPPED"


def new_name(kit, right):
    table("users", {"pk": "ann", "name": "Ann"})
    return (shop.rename_consistent if right else shop.rename)("Anna") == "Anna"


def new_name_stub(kit, right):
    user = {"service": "dynamodb", "operation": "GetItem", "plain": True, "times": 1}
    old, new = ({**user, "response": {"Item": {"pk": "ann", "name": n}}} for n in ("Ann", "Anna"))
    kit.load_doc({"aws": [old, {"service": "dynamodb", "operation": "UpdateItem"}, new]})
    return (shop.rename_consistent if right else shop.rename)("Anna") == "Anna"


def all_saved(kit, right):
    items = table("items")
    shop.save(["a", "b", "c"], resend=right)
    return len(items.scan()["Items"]) == 3


def all_loaded(kit, right):
    table("items", *({"pk": i} for i in "abc"))
    return shop.load(["a", "b", "c"], resend=right) == ["a", "b", "c"]


def all_loaded_stub(kit, right):
    found = {"items": [{"pk": {"S": i}} for i in "abc"]}
    kit.load_doc({"aws": [{"service": "dynamodb", "operation": "BatchGetItem", "response": {"Responses": found}}]})
    return shop.load(["a", "b", "c"], resend=right) == ["a", "b", "c"]


def all_sent(kit, right):
    if kit.moto:
        queue()
    else:
        fine = [{"Id": str(n), "MessageId": f"m-{n}", "MD5OfMessageBody": "x"} for n in range(3)]
        entries = [{"MessageBody": b} for b in "abc"]
        kit.load_doc(
            {
                "aws": [
                    {
                        "service": "sqs",
                        "operation": "SendMessageBatch",
                        "match": {"Entries": entries},
                        "times": 1,
                        "response": {"Successful": fine},
                    }
                ]
            }
        )
    story, got = flow(kit), []
    story.on("jobs", "the job is done", lambda event, context: got.append(event["Records"][0]["body"]))
    story.when("three jobs are sent", shop.send, list("abc"), right)
    return sorted(set(got)) == ["a", "b", "c"]


def all_published(kit, right):
    from moto.sns.models import sns_backends

    arn = topic("news")
    shop.publish(["a", "b", "c"], resend=right)
    return sorted(n[1] for n in sns_backends["123456789012"][R].topics[arn].sent_notifications) == ["a", "b", "c"]


def all_emitted(kit, right):
    if not kit.moto:
        number = itertools.count(1)
        kit.answer("events.PutEvents", lambda r: {"Entries": [{"EventId": f"e-{next(number)}"} for _ in r["Entries"]]})
    story, got = flow(kit), []
    story.on("events:default/Sold", "it is counted", lambda event, context: got.append(event["detail"]["text"]))
    story.when("three are sold", shop.emit, list("abc"), right)
    return sorted(set(got)) == ["a", "b", "c"]


def counted(kit, right):
    if kit.moto:
        table("users", {"pk": "ann"})
    else:
        kit.load_doc({"aws": [{"service": "dynamodb", "operation": "Scan", "response": {"Count": 1}, "times": 1}]})
    return (shop.count_users if right else shop.count_users_no_retry)() == 1


def drained(kit, right):
    if kit.moto:
        queue()
        shop.send(list("abc"))
    else:
        got = [{"Body": b, "ReceiptHandle": b} for b in "abc"]
        receive = {"service": "sqs", "operation": "ReceiveMessage"}
        kit.load_doc(
            {
                "aws": [
                    {**receive, "times": 1, "response": {"Messages": got}},
                    {**receive, "response": {}, "lenient": True},
                    {"service": "sqs", "operation": "DeleteMessage"},
                ]
            }
        )
    first = shop.drain(until_empty=right)
    return first == ["a", "b", "c"]


def found(kit, right):
    items = [{"pk": "ann", "sk": n, "paid": n > 1} for n in (1, 2, 3)]
    table("orders", *items, sort="sk")
    return all(shop.paid_orders(op, follow_key=right) == [2, 3] for op in ("query", "scan"))


def found_stub(kit, right):
    items = [{"pk": "ann", "sk": n} for n in (2, 3)]
    for operation in ("Query", "Scan"):
        stub = {"service": "dynamodb", "operation": operation, "plain": True, "times": 1}
        kit.load_doc({"aws": [{**stub, "response": {"Items": items, "Count": 2, "ScannedCount": 3}}]})
    return all(shop.paid_orders(op, follow_key=right) == [2, 3] for op in ("query", "scan"))


CASES = [
    ("duplicate", paid_once, ()),
    ("reorder", last_status, ()),
    ("stale_read", new_name, MOTO),
    ("stale_read", new_name_stub, ()),
    ("partial_batch", all_saved, MOTO),
    ("partial_batch", all_loaded, MOTO),
    ("partial_batch", all_loaded_stub, ()),
    ("partial_batch", all_sent, MOTO),
    ("partial_batch", all_sent, ()),
    ("partial_batch", all_published, MOTO),
    ("partial_batch", all_emitted, MOTO),
    ("partial_batch", all_emitted, ()),
    ("throttle", counted, MOTO),
    ("throttle", counted, ()),
    ("fewer_messages", drained, MOTO),
    ("fewer_messages", drained, ()),
    ("empty_page", found, MOTO),
    ("empty_page", found_stub, ()),
]


def works(check, moto, right, **weather):
    """Did the service do its work? The end-of-test checks (unused stubs, calls without a stub) count too."""
    kit = Kit(moto=list(moto), settle=0, **weather)
    try:
        with kit:
            done = check(kit, right)
    except (ClientError, AssertionError):
        done = False
    return done, kit.weather


@pytest.mark.parametrize(
    "effect, check, moto", CASES, ids=[f"{e}-{c.__name__}-{'moto' if m else 'stubs'}" for e, c, m in CASES]
)
def test_each_effect_finds_its_bug_and_spares_the_right_service(effect, check, moto):
    assert works(check, moto, right=False, weather="calm")[0]  # what a test without weather sees
    assert works(check, moto, right=True, weather="calm")[0]
    broke, weather = works(check, moto, right=False, weather=[effect], seed=1)
    assert not broke and weather.applied and {a.partition(":")[0] for a in weather.applied} == {effect}
    held, weather = works(check, moto, right=True, weather=[effect], seed=1)
    assert held and bool(weather.applied) != (effect == "stale_read"), weather.report()  # never with ConsistentRead
    rough = [works(check, moto, right=False, weather="rough", seed=s) for s in SEEDS]
    assert any(not ok and any(a.startswith(effect) for a in w.applied) for ok, w in rough)
    for seed in SEEDS:
        held, weather = works(check, moto, right=True, weather="rough", seed=seed)
        assert held, weather.report()


def a_day(kit):
    """Every correct service of this file in one test, each with its own tables and queues."""
    table("users", {"pk": "ann", "name": "Ann"})
    items, sales = table("items"), set()
    table("orders", *({"pk": "ann", "sk": n, "paid": n > 1} for n in (1, 2, 3)), sort="sk")
    for name in ("jobs", "pay", "status"):
        queue(name)
    with setup():
        shop._client("s3").create_bucket(Bucket="files")
    story, payments, orders, files = flow(kit), shop.Payments(), shop.Orders(), shop.Files()
    story.on("pay", "payments are taken", payments.charge_once, batch_size=5)
    story.on("status", "the status is kept", orders.follow_versions)
    story.on("s3:files", "the size is kept", files.follow_sequencer)
    story.on("events:default/Sold", "it is counted", lambda event, context: sales.add(event["detail"]["text"]))
    with story.when("the shop is open"):
        assert shop.rename_consistent("Anna") == "Anna"
        shop.save(["a", "b", "c"])
        assert shop.load(["a", "b", "c"]) == ["a", "b", "c"]
        assert [shop.paid_orders(op) for op in ("query", "scan")] == [[2, 3], [2, 3]]
        assert shop.count_users() == 1
        shop.send(list("abc"))
        assert shop.drain() == ["a", "b", "c"]
        shop.emit(list("abc"))
        for amount in ("10", "20", "30"):
            shop.send_one("pay", amount)
        for version, status in enumerate(("PAID", "PACKED", "SHIPPED"), 1):
            shop.send_one("status", json.dumps({"status": status, "version": version}))
        for size in (1, 2):
            shop._client("s3").put_object(Bucket="files", Key="report", Body=b"x" * size)
    story.check_flow()
    assert len(items.scan()["Items"]) == 3
    assert (sorted(payments.taken), orders.status, files.size) == (["10", "20", "30"], "SHIPPED", 2)
    assert sales == {"a", "b", "c"}


def test_correct_services_never_fail_under_rough():
    """The promise of the profile, over 200 seeds; and over them every effect did strike."""
    struck = set()
    for seed in range(200):
        kit = Kit(moto=MOTO, settle=0, weather="rough", seed=seed)
        try:
            with kit:
                a_day(kit)
        except BaseException as e:
            raise AssertionError(kit.weather.report()) from e
        struck |= {a.partition(":")[0] for a in kit.weather.applied}
    assert struck == set(kit.weather.effects) - {"stale_read"}  # these services ask for consistent reads


@pytest.mark.parametrize("check", [c for _, c, moto in CASES if not moto], ids=lambda c: c.__name__)
def test_correct_services_with_stubs_never_fail_under_rough(check):
    for seed in range(200):
        held, weather = works(check, (), right=True, weather="rough", seed=seed)
        assert held, weather.report()
