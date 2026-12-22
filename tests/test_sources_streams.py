"""Roadmap 4.4 and 4.5 (designs D and F): stream records reach a handler as Lambda's event source mapping delivers
them, and schedules fire when the test says so. Rules and pages: the docstring of `sources.run_shards`."""

import base64
import json
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest

from mockkit import Kit, MockError, sources
from mockkit.sources import run_shards
from mockkit.story import Story

R = "eu-central-1"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def fake_aws(monkeypatch):
    for name, value in (("ACCESS_KEY_ID", "testing"), ("SECRET_ACCESS_KEY", "testing"), ("DEFAULT_REGION", R)):
        monkeypatch.setenv(f"AWS_{name}", value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


# -- the delivery rules, without a story -----------------------------------------------------------------------------
class Lambda:
    """An `invoke` for `run_shards` that fails while a batch holds one of `poison`, and keeps what it was given."""

    def __init__(self, *poison, heals_after=None):
        self.poison, self.heals_after, self.batches = set(poison), heals_after, []

    def __call__(self, shard, records):
        self.batches.append(records)
        bad = self.poison & set(records)
        healed = (
            self.heals_after is not None and sum(bool(self.poison & set(b)) for b in self.batches) > self.heals_after
        )
        return (None, "boom") if bad and not healed else None


def test_records_arrive_in_order_in_batches_of_one_shard():
    fn = Lambda()
    assert list(run_shards({"a": [1, 2, 3], "b": [7, 8]}, fn, batch_size=2)) == []
    assert fn.batches == [[1, 2], [7, 8], [3]]


def test_a_failing_batch_holds_up_its_shard_and_no_other():
    fn = Lambda(1, heals_after=3)
    assert list(run_shards({"a": [1, 2], "b": [7, 8]}, fn, batch_size=1)) == []
    assert fn.batches == [[1], [7], [1], [8], [1], [1], [2]]


def test_a_batch_out_of_retries_is_discarded_and_the_shard_goes_on():
    fn = Lambda(1)
    (gone,) = run_shards({"a": [1, 2, 3]}, fn, batch_size=2, retries=2)
    assert fn.batches == [[1, 2], [1, 2], [1, 2], [3]]
    assert (gone.records, gone.tries, gone.blocked, gone.why) == ([1, 2], 3, False, ["boom"] * 3)


def test_without_a_retry_limit_a_batch_that_never_works_blocks_its_shard():
    fn, shards = Lambda(1), {"a": [1, 2], "b": [7]}
    (gone,) = run_shards(shards, fn, batch_size=1)
    assert (gone.records, gone.tries, gone.blocked) == ([1], 10, True)
    assert fn.batches.count([7]) == 1 and [2] not in fn.batches
    assert shards["a"] == [2]


def test_bisect_isolates_the_bad_record_and_splitting_costs_no_retry():
    fn = Lambda(3)
    (gone,) = run_shards({"a": [1, 2, 3, 4, 5]}, fn, retries=1, bisect=True)
    assert fn.batches == [[1, 2, 3, 4, 5], [1, 2, 3], [1, 2], [3], [3], [4, 5]]
    assert (gone.records, gone.tries) == ([3], 2)


def test_bisect_cuts_a_partly_failed_batch_at_the_checkpoint_and_that_costs_no_retry():
    batches = []

    def reports_three(shard, records):
        batches.append(records)
        return (records.index(3), "three") if 3 in records else None

    (gone,) = run_shards({"a": [1, 2, 3, 4]}, reports_three, retries=1, bisect=True)
    assert batches == [[1, 2, 3, 4], [3, 4], [3, 4]]
    assert (gone.records, gone.tries) == ([3, 4], 2)


def test_a_partial_failure_starts_again_at_the_checkpoint():
    batches = []

    def fails_at_three(shard, records):
        batches.append(records)
        return (records.index(3), "three") if 3 in records and len(batches) < 3 else None

    assert list(run_shards({"a": [1, 2, 3, 4]}, fails_at_three, retries=5)) == []
    assert batches == [[1, 2, 3, 4], [3, 4], [3, 4]]


# -- what a handler reports --------------------------------------------------------------------------------------------
RECORDS = sources.kinesis("s", "a", "b", "c")["Records"]
IDS = [r["kinesis"]["sequenceNumber"] for r in RECORDS]


def items(*ids):
    return {"batchItemFailures": [{"itemIdentifier": i} for i in ids]}


@pytest.mark.parametrize(
    "value, first",
    [
        (None, "all went well"),
        ({}, "all went well"),
        ({"batchItemFailures": []}, "all went well"),
        ({"batchItemFailures": None}, "all went well"),
        (items(IDS[1]), 1),
        (items(IDS[2], IDS[1]), 1),  # the lowest sequence number is the checkpoint
        (items(IDS[0]), 0),
        (items(""), None),  # from here on: the whole batch failed
        (items(None), None),
        ({"batchItemFailures": [{"itemIdentifer": IDS[2]}]}, None),
        (items(IDS[2], "unknown"), None),
        ({"batchItemFailures": "x"}, None),
        ("done", None),
    ],
)
def test_the_checkpoint_of_a_partial_batch_response(value, first):
    found = sources._checkpoint(value, RECORDS)
    assert (found[0] if found else "all went well") == first


# -- through a story, with moto --------------------------------------------------------------------------------------
@pytest.fixture
def flow():
    """A kit with moto, and a story; a consumer registered with `flow.on` keeps what its handler got."""
    kit = Kit(settle=0, strict=False, moto=["dynamodb", "kinesis"])
    with kit:
        story = Story(kit, Path("."), Path("."))
        story.calls = []

        def on(source, handler=lambda event, context: None, **options):
            def wrapped(event, context):
                story.calls.append(event["Records"])
                return handler(event, context)

            story.on(source, "the consumer runs", wrapped, **options)

        story.listen = on
        yield story


def seen(story):
    return [[(r["eventName"], r["dynamodb"]["Keys"]["pk"]["S"]) for r in batch] for batch in story.calls]


def orders(story, **options):
    return story.kit.table("orders", {"pk": "o-0", "qty": 1}, stream=True, **options)


def test_a_dynamodb_stream_handler_gets_the_writes_of_the_step(flow):
    table = orders(flow)
    table.put_item(Item={"pk": "before"})  # written before the consumer was there
    flow.listen("dynamodb:orders")

    def writes():
        table.put_item(Item={"pk": "o-1", "qty": 2, "note": b"\x00"})
        table.update_item(Key={"pk": "o-1"}, UpdateExpression="SET qty = :q", ExpressionAttributeValues={":q": 3})
        table.put_item(Item={"pk": "o-0", "qty": 1})  # changes nothing: DynamoDB writes no record
        with table.batch_writer() as batch:
            batch.delete_item(Key={"pk": "o-1"})
            batch.delete_item(Key={"pk": "not there"})

    assert flow.when("orders change", writes).error is None
    assert seen(flow) == [[("INSERT", "o-1"), ("MODIFY", "o-1"), ("REMOVE", "o-1")]]
    records = flow.calls[0]
    assert records[1]["dynamodb"]["OldImage"]["qty"] == {"N": "2"}
    assert records[1]["dynamodb"]["NewImage"] == {"pk": {"S": "o-1"}, "qty": {"N": "3"}, "note": {"B": "AA=="}}
    assert records[0]["eventSourceARN"].startswith(f"arn:aws:dynamodb:{R}:123456789012:table/orders/stream/")
    assert {r["awsRegion"] for r in records} == {R}
    built = sources.dynamodb_stream("orders", sources.Change(new={"pk": "o-1", "qty": 2, "note": b"\x00"}))
    assert records[0].keys() == built["Records"][0].keys()
    assert records[0]["dynamodb"].keys() == built["Records"][0]["dynamodb"].keys()
    assert records[0]["dynamodb"]["SizeBytes"] == built["Records"][0]["dynamodb"]["SizeBytes"]
    flow.check_flow()


@pytest.mark.parametrize(
    "view, images", [("KEYS_ONLY", set()), ("NEW_IMAGE", {"NewImage"}), ("OLD_IMAGE", {"OldImage"})]
)
def test_the_view_type_of_the_table_is_kept(flow, view, images):
    table = flow.kit.table("orders", {"pk": "o-0"}, stream=view)
    flow.listen("dynamodb:orders")
    flow.when("a change", table.put_item, Item={"pk": "o-0", "qty": 1})
    ((record,),) = flow.calls
    assert (record["eventName"], record["dynamodb"]["StreamViewType"]) == ("MODIFY", view)
    assert {k for k in record["dynamodb"] if k.endswith("Image")} == images


def test_a_stream_handler_gets_up_to_batch_size_records_and_a_context(flow):
    table, names = orders(flow), []
    flow.listen(
        "dynamodb:orders",
        lambda e, c: names.append((c.function_name, c.get_remaining_time_in_millis())),
        batch_size=2,
        function_name="projector",
        timeout=9,
    )

    def three():
        for i in range(3):
            table.put_item(Item={"pk": str(i)})

    flow.when("three orders", three)
    assert [len(b) for b in flow.calls] == [2, 1]
    assert names == [("projector", 9000)] * 2


def test_a_failing_stream_batch_is_delivered_again_before_later_records(flow):
    table = orders(flow)

    def first_try_fails(event, context):
        if len(flow.calls) == 1:
            raise RuntimeError("throttled")

    flow.listen("dynamodb:orders", first_try_fails, batch_size=1)

    def two():
        table.put_item(Item={"pk": "a"})
        table.put_item(Item={"pk": "b"})

    flow.when("two orders", two)
    assert seen(flow) == [[("INSERT", "a")], [("INSERT", "a")], [("INSERT", "b")]]
    assert [s.text for s in flow.steps[1:]] == [
        "the consumer runs",
        "the consumer runs (delivered again)",
        "the consumer runs",
    ]
    assert flow.steps[1].after == "two orders"


def boom(event, context):
    raise RuntimeError("boom")


def test_a_blocked_shard_fails_the_test_with_the_history(flow):
    table = orders(flow)
    flow.listen("dynamodb:orders", boom, batch_size=1)

    def two():
        table.put_item(Item={"pk": "a"})
        table.put_item(Item={"pk": "b"})

    with pytest.raises(MockError, match="is blocked: 1 .*failed 10 times, and 1 more wait") as e:
        flow.when("two orders", two)
    assert "try 10: RuntimeError: boom" in str(e.value)
    assert isinstance(e.value.__cause__, RuntimeError)
    assert flow.steps[-1].status == "error"


def test_records_lost_after_the_last_retry_fail_the_test_unless_they_are_kept(flow):
    table = orders(flow)
    flow.listen("dynamodb:orders", boom, retries=1)
    with pytest.raises(MockError, match="1 .* are lost: they failed 2 times with retries=1"):
        flow.when("an order", table.put_item, Item={"pk": "a"})


def test_on_failure_gets_the_invocation_record_of_the_aws_sample(flow):
    table, notes = orders(flow), []
    flow.listen("dynamodb:orders", boom, retries=1, on_failure="lost", function_name="projector")
    flow.on("lost", "the team is told", lambda e, c: notes.append(json.loads(e["Records"][0]["body"])))
    flow.when("an order", table.put_item, Item={"pk": "a"})
    (note,) = notes
    sample = json.loads((ROOT / "tests/aws_samples/docs-DynamoDBFailure.json").read_text())
    assert kinds(note) == kinds(sample)
    record = flow.calls[0][0]
    assert note["requestContext"]["approximateInvokeCount"] == 2
    assert note["requestContext"]["functionArn"].endswith(":function:projector")
    info = note["DDBStreamBatchInfo"]
    assert (info["startSequenceNumber"], info["batchSize"]) == (record["dynamodb"]["SequenceNumber"], 1)
    assert info["streamArn"] == record["eventSourceARN"]
    assert [json.loads(b) for b in flow.dead_letters("lost")] == notes


def kinds(v):
    return {k: kinds(x) for k, x in v.items()} if isinstance(v, dict) else type(v).__name__


def test_bisect_and_partial_batch_responses_work_in_a_flow(flow):
    table = orders(flow)

    def reports(event, context):
        bad = [r for r in event["Records"] if r["dynamodb"]["Keys"]["pk"]["S"] == "bad"]
        return items(*(r["dynamodb"]["SequenceNumber"] for r in bad))

    options = {"retries": 1, "on_failure": "lost"}
    flow.listen("dynamodb:orders", reports, report_batch_item_failures=True, bisect_on_error=True, **options)

    def three():
        for pk in ("a", "bad", "c"):
            table.put_item(Item={"pk": pk})

    flow.when("three orders", three)
    got = [[pk for _, pk in b] for b in seen(flow)]
    assert got == [["a", "bad", "c"], ["bad", "c"], ["bad", "c"]]
    assert json.loads(flow.dead_letters("lost")[0])["DDBStreamBatchInfo"]["batchSize"] == 2


def test_the_answer_is_ignored_without_report_batch_item_failures(flow):
    table = orders(flow)
    flow.listen("dynamodb:orders", lambda e, c: items(e["Records"][0]["dynamodb"]["SequenceNumber"]))
    flow.when("an order", table.put_item, Item={"pk": "a"})
    assert len(flow.calls) == 1


def test_a_handler_over_its_timeout_failed(flow):
    table = orders(flow)

    def slow_once(event, context):
        if len(flow.calls) == 1:
            flow.kit.clock.advance(seconds=5)

    flow.listen("dynamodb:orders", slow_once, timeout=4)
    flow.when("an order", table.put_item, Item={"pk": "a"})
    assert len(flow.calls) == 2


def test_a_missing_stub_in_a_stream_handler_is_a_test_problem_not_a_retry(flow):
    table = orders(flow)
    flow.listen("dynamodb:orders", lambda e, c: boto3.client("ssm").get_parameter(Name="x"))
    with flow.kit.expect_no_stub(), pytest.raises(MockError, match="no stub for ssm.GetParameter"):
        flow.when("an order", table.put_item, Item={"pk": "a"})
    assert len(flow.calls) == 1


def test_twice_delivers_the_same_records_again(flow):
    table = orders(flow)
    flow.delivery = "twice"
    flow.listen("dynamodb:orders")

    def two():
        table.put_item(Item={"pk": "a"})
        table.put_item(Item={"pk": "b"})

    flow.when("two orders", two)
    assert seen(flow) == [[("INSERT", "a"), ("INSERT", "b")]] * 2


def test_at_once_runs_before_the_next_write_and_a_handlers_own_write_waits_its_turn(flow):
    table, log = orders(flow), []
    flow.delivery = "at_once"

    def follow_up(event, context):
        pk = event["Records"][0]["dynamodb"]["Keys"]["pk"]["S"]
        log.append(f"start {pk}")
        if pk == "a":
            table.put_item(Item={"pk": "from the handler"})
        log.append(f"end {pk}")

    flow.listen("dynamodb:orders", follow_up)

    def two():
        table.put_item(Item={"pk": "a"})
        log.append("a is written")
        table.put_item(Item={"pk": "b"})

    flow.when("two orders", two)
    own = "from the handler"
    assert log == ["start a", "end a", f"start {own}", f"end {own}", "a is written", "start b", "end b"]


def test_manual_delivery_hands_over_the_one_waiting_record(flow):
    table = orders(flow)
    flow.delivery = "manual"
    flow.listen("dynamodb:orders")
    flow.when("an order", table.put_item, Item={"pk": "a"})
    assert flow.calls == []
    flow.deliver("dynamodb:orders", times=2)
    assert seen(flow) == [[("INSERT", "a")]] * 2


def test_a_kinesis_handler_gets_the_records_of_its_stream_per_shard(flow):
    flow.kit.stream("clicks", shards=2)
    flow.kit.stream("other")
    flow.listen("kinesis:clicks")
    kinesis = boto3.client("kinesis")

    def clicks():
        kinesis.put_record(StreamName="clicks", Data=b"\xff", PartitionKey="ann")
        kinesis.put_records(
            StreamName="clicks", Records=[{"Data": json.dumps(i), "PartitionKey": str(i)} for i in range(6)]
        )
        kinesis.put_record(StreamName="other", Data=b"x", PartitionKey="ann")

    flow.when("people click", clicks)
    shards = [{r["eventID"].partition(":")[0] for r in batch} for batch in flow.calls]
    assert sorted(map(tuple, shards)) == [("shardId-000000000000",), ("shardId-000000000001",)]
    data = [base64.b64decode(r["kinesis"]["data"]) for batch in flow.calls for r in batch]
    assert sorted(data) == [b"0", b"1", b"2", b"3", b"4", b"5", b"\xff"]
    for batch in flow.calls:
        numbers = [int(r["kinesis"]["sequenceNumber"]) for r in batch]
        assert numbers == sorted(numbers)
    assert {r["eventSourceARN"] for b in flow.calls for r in b} == {f"arn:aws:kinesis:{R}:123456789012:stream/clicks"}


def test_a_kinesis_failure_note_has_the_fields_of_the_aws_sample(flow):
    flow.kit.stream("clicks")
    flow.listen("kinesis:clicks", boom, retries=0, on_failure="lost")
    flow.when("a click", boto3.client("kinesis").put_record, StreamName="clicks", Data=b"x", PartitionKey="a")
    (note,) = map(json.loads, flow.dead_letters("lost"))
    assert kinds(note) == kinds(json.loads((ROOT / "tests/aws_samples/docs-KinesisFailure.json").read_text()))


def test_kinesis_works_with_stubs_and_a_refused_record_is_not_delivered():
    answer = {
        "FailedRecordCount": 1,
        "Records": [
            {"ShardId": "shardId-000000000003", "SequenceNumber": "5"},
            {"ErrorCode": "ProvisionedThroughputExceededException", "ErrorMessage": "slow down"},
        ],
    }
    kit, got = Kit(settle=0), []
    kit.load_doc({"aws": [{"service": "kinesis", "operation": "PutRecords", "response": answer}]})
    with kit:
        story = Story(kit, Path("."), Path("."))
        story.on("kinesis:clicks", "the click is counted", lambda e, c: got.extend(e["Records"]))
        records = [{"Data": d, "PartitionKey": "k"} for d in (b"a", b"b")]
        arn = f"arn:aws:kinesis:{R}:123456789012:stream/clicks"
        story.when("two clicks", boto3.client("kinesis").put_records, StreamARN=arn, Records=records)
    assert [r["eventID"] for r in got] == ["shardId-000000000003:5"]


@pytest.mark.parametrize(
    "options, error, why",
    [
        ({"batch_size": 0}, ValueError, "batch_size must be 1 to 10000"),
        ({"retries": 10001}, ValueError, "retries must be 0 to 10000 for a stream"),
        ({"timeout": 0}, ValueError, "timeout must be above 0"),
        ({"dead_letter": "x"}, TypeError, "a stream has retries and on_failure"),
        ({"max_receive_count": 2}, TypeError, "a stream has retries and on_failure"),
    ],
)
def test_stream_options_are_checked(flow, options, error, why):
    with pytest.raises(error, match=why):
        flow.on("kinesis:clicks", "x", boom, **options)


def test_stream_options_on_other_sources_and_streams_without_moto_or_stream_are_refused(flow):
    with pytest.raises(TypeError, match="bisect_on_error and on_failure are for dynamodb: and kinesis:"):
        flow.on("sqs:q", "x", boom, bisect_on_error=True)
    with pytest.raises(TypeError, match="use a queue name, sns:"):
        flow.on("kafka:x", "x", boom)
    flow.kit.table("plain")
    with pytest.raises(MockError, match=r"table 'plain' has no stream: .*stream=True"):
        flow.on("dynamodb:plain", "x", boom)
    with Kit(settle=0) as kit, pytest.raises(MockError, match=r"moto=\['dynamodb'\].*sources\.dynamodb_stream"):
        Story(kit, Path("."), Path(".")).on("dynamodb:orders", "x", boom)


# -- schedules --------------------------------------------------------------------------------------------------------
def test_a_schedule_fires_once_at_the_time_the_test_says(flow):
    got = []
    flow.on("schedule:nightly", "old orders are closed", lambda e, c: got.append(e))
    flow.tick("nightly", at=datetime(2026, 12, 24, 1, 30, tzinfo=timezone.utc))
    ((event),) = got
    assert (event["time"], event["source"], event["detail"]) == ("2026-12-24T01:30:00Z", "aws.events", {})
    assert event["resources"] == [f"arn:aws:events:{R}:123456789012:rule/nightly"]
    flow.kit.clock.advance(days=1)
    flow.tick("schedule:nightly")
    assert got[1]["time"] == "2026-12-25T01:30:00Z"
    assert [s.text for s in flow.steps] == ["old orders are closed"] * 2


def test_a_scheduler_schedule_sends_its_input(flow):
    got = []
    flow.on("scheduler:nightly", "old orders are closed", lambda e, c: got.append(e))
    flow.tick("nightly")
    flow.tick("nightly", input={"days": 30, "arn": "<aws.scheduler.schedule-arn>"})
    assert (got[0]["source"], got[0]["detail"]) == ("aws.scheduler", "{}")
    assert got[1] == {"days": 30, "arn": f"arn:aws:scheduler:{R}:123456789012:schedule/default/nightly"}


def test_a_failing_schedule_is_retried_as_an_asynchronous_invocation_and_then_fails_the_test(flow):
    calls = []

    def broken(event, context):
        calls.append(event)
        raise KeyError("days")

    flow.on("schedule:nightly", "old orders are closed", broken, retries=2)
    with pytest.raises(KeyError, match="days"):
        flow.tick("nightly")
    assert len(calls) == 3


def test_ticking_an_unknown_schedule_says_what_to_register(flow):
    with pytest.raises(MockError, match=r"no story\.on\('schedule:nightly', \.\.\.\) before it"):
        flow.tick("nightly")
