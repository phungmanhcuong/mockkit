"""Design D: the poller's options hold however the messages are timed (`story.delivery`), the redelivery cap counts
loops and not honest messages, and what the handler answers is read as AWS reads it.

At-least-once: "Lambda event source mappings process each event at least once, and duplicate processing of records can
occur" (https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html)."""

import datetime

import pytest
from flow_helper import Flow, attributes

from mockkit import MockError
from mockkit.story import DELIVERIES

SQS_ERRORS = "https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html"


def drain(f):
    """Hand over what is waiting, one poll at a time, as a test with "manual" does."""
    while f.delivery == "manual" and f.story._waiting.visible:
        f.story.deliver(f.queue)


@pytest.mark.parametrize("delivery", DELIVERIES)
def test_the_handler_gets_a_context_and_its_partial_failures_count_in_every_mode(delivery):
    done = []

    def handler(event, context):
        assert context.get_remaining_time_in_millis() == 30000
        failed = []
        for r in event["Records"]:
            if r["body"] == "b" and r["attributes"]["ApproximateReceiveCount"] == "1":
                failed.append({"itemIdentifier": r["messageId"]})
            else:
                done.append(r["body"])
        return {"batchItemFailures": failed}

    with Flow(delivery=delivery, report_batch_item_failures=True, timeout=30) as f:
        f.on(handler)
        f.send("a", "b", "c")
        drain(f)
        f.story.check_results()
        f.story.check_flow()
    assert set(done) == {"a", "b", "c"}  # b came back once and was handled then
    assert len(done) == (6 if delivery == "twice" else 3)


def test_twice_delivers_a_handled_batch_a_second_time_with_a_higher_receive_count():
    with Flow(delivery="twice", batch_size=2) as f:
        f.on()
        f.send("a", "b", "c")
    assert f.calls == [["a", "b"], ["a", "b"], ["c"], ["c"]]
    assert attributes(f.events[1], "ApproximateReceiveCount") == ["2", "2"]
    assert f.events[0]["Records"][0]["messageId"] == f.events[1]["Records"][0]["messageId"]


def test_at_once_handles_the_message_before_the_sender_goes_on_and_retries_it():
    log = []

    def handler(event, context):
        log.append("handled")
        if len(log) == 1:
            raise RuntimeError("boom")

    with Flow(delivery="at_once", batch_size=10) as f:
        f.on(handler)

        def place():
            f._send(["a"], {})
            log.append("sender goes on")

        f.story.when("an order is placed", place)
        f.story.check_results()  # a failed batch is not the test's failure: it was retried
    assert log == ["handled", "handled", "sender goes on"]


def test_manual_delivers_one_batch_per_call_and_shows_the_functions_error():
    def handler(event, context):
        if len(f.calls) == 1:
            raise RuntimeError("boom")

    with Flow(delivery="manual", batch_size=2) as f:
        f.on(handler)
        f.send("a", "b", "c")
        assert f.calls == []
        first = f.story.deliver("orders")
        assert first.raised(RuntimeError, match="boom")
        f.story.deliver("orders")
        f.story.deliver("orders")
        f.story.check_flow()
        f.story.check_results()
        with pytest.raises(AssertionError, match="0 messages from 'orders' are waiting"):
            f.story.deliver("orders")
    assert f.calls == [["a", "b"], ["c", "a"], ["b"]]


def test_manual_with_times_hands_the_same_batch_over_again():
    with Flow(delivery="manual", batch_size=10) as f:
        f.on()
        f.send("a", "b")
        f.story.deliver("orders", times=2)
        f.story.check_flow()
    assert f.calls == [["a", "b"], ["a", "b"]]


def test_a_batch_that_timed_out_shows_it_in_the_result():
    with Flow(delivery="manual", timeout=5) as f:
        f.on(lambda event, context: f.clock.advance(seconds=6) and None)
        f.send("a")
        assert f.story.deliver("orders").raised(TimeoutError, match="timed out after 5.00 seconds")


def test_sixty_messages_through_a_batch_size_of_one_are_all_delivered():
    with Flow(batch_size=1) as f:
        f.on()
        f.send(*[str(n) for n in range(60)])
        f.story.check_results()
    assert len(f.calls) == 60


def test_sixty_messages_to_a_plain_consumer_are_all_delivered():
    with Flow() as f:
        f.on()
        f.send(*[str(n) for n in range(60)])
        f.story.check_results()
    assert len(f.calls) == 60


@pytest.mark.parametrize("delivery", ["after", "at_once"])
@pytest.mark.parametrize("options", [{}, {"batch_size": 1}], ids=["plain", "poller"])
def test_a_flow_that_sends_itself_messages_stops_with_the_consumer_named(delivery, options):
    with Flow(delivery=delivery) as f:
        f.on(lambda event, context: f._send(["again"], {}), **options)
        with pytest.raises(MockError, match="more than 50 deliveries to 'the worker handles orders'") as e:
            f.send("first")
        assert "send itself messages" in str(e.value) and "again" in str(e.value)


@pytest.mark.parametrize("delivery", ["after", "at_once"])
def test_a_loop_that_sends_two_messages_each_round_stops_too(delivery):
    with Flow(delivery=delivery) as f:
        f.on(lambda event, context: f._send(["again", "again"], {}), batch_size=1)
        with pytest.raises(MockError, match="more than (50 deliveries|1000 AWS calls)"):
            f.send("first")


@pytest.mark.parametrize("options", [{}, {"batch_size": 1}], ids=["plain", "poller"])
def test_one_message_that_comes_back_for_ever_stops_too(options):
    with Flow(delivery="manual") as f:
        f.on(**options)
        f.send("again")
        with pytest.raises(MockError, match="more than 50 receives of one message"):
            f.story.deliver("orders", times=60)
    assert len(f.calls) == 50


def test_a_message_listed_twice_in_batch_item_failures_comes_back_once():
    def handler(event, context):
        if len(f.calls) == 1:
            ident = event["Records"][1]["messageId"]
            return {"batchItemFailures": [{"itemIdentifier": ident}, {"itemIdentifier": ident}]}

    with Flow(report_batch_item_failures=True) as f:
        f.on(handler)
        f.send("a", "b", "c")
    assert f.calls == [["a", "b", "c"], ["b"]]


@pytest.mark.parametrize("extra", [datetime.datetime(2026, 1, 1), {1, 2}, b"x"], ids=["datetime", "set", "bytes"])
def test_an_answer_that_is_not_json_is_an_invalid_response(extra):
    """The runtime cannot send it: the function failed, so the whole batch comes back."""

    def handler(event, context):
        if len(f.calls) == 1:
            return {"batchItemFailures": [{"itemIdentifier": event["Records"][0]["messageId"]}], "at": extra}

    with Flow(report_batch_item_failures=True) as f:
        f.on(handler)
        f.send("a", "b")
    assert f.calls == [["a", "b"], ["a", "b"]]


def test_an_id_two_messages_of_the_batch_share_is_refused():
    """A stub that answers every SendMessage alike gives all messages one id, so the answer cannot be read."""
    with Flow(moto=()) as f:
        f.kit.aws.entries.clear()
        f.kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": {"MessageId": "same"}}]})
        f.on(lambda e, c: {"batchItemFailures": [{"itemIdentifier": "same"}]}, report_batch_item_failures=True)
        with pytest.raises(MockError, match="2 messages of the batch have the MessageId 'same'"):
            f.send("a", "b")


def test_a_dead_letter_queue_needs_a_receive_count():
    with Flow() as f, pytest.raises(ValueError, match="dead_letter='orders-dlq' needs max_receive_count="):
        f.on(dead_letter="orders-dlq")


def test_function_name_alone_makes_a_poller_as_the_guide_says():
    seen = []
    with Flow() as f:
        f.on(lambda event, context: seen.append(context.function_name), function_name="order-worker")
        f.send("a", "b")
    assert seen == ["order-worker"] and f.calls == [["a", "b"]]


def test_mode_names_the_two_ways_and_refuses_a_mix():
    with Flow() as f:
        f.on(mode="poller")
        f.send("a", "b")
        assert f.calls == [["a", "b"]]
    with Flow() as f:
        f.on(mode="direct")
        f.send("a", "b")
        assert f.calls == [["a"], ["b"]]
    with Flow() as f:
        with pytest.raises(TypeError, match="mode='direct'"):
            f.on(mode="direct", batch_size=5)
        with pytest.raises(ValueError, match="direct, poller"):
            f.on(mode="stream")


def test_the_failure_and_the_way_back_are_shown_in_the_steps():
    def handler(event, context):
        if len(f.calls) == 1:
            raise RuntimeError("boom")

    with Flow(batch_size=10) as f:
        f.on(handler)
        f.send("a", "b")
        assert "RuntimeError: boom; 2 of 2 messages go back" in f.story.transcript()
