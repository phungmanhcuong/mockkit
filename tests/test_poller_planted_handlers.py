"""Design D, "the planted-bug list": four handlers with the mistakes the poller is there to find. The same flow test
fails for each of them and passes for the handler written as AWS asks."""

import pytest
from flow_helper import Flow

from mockkit import MockError


def reads_only_the_first_record(event, context, shop):
    shop.charge(event["Records"][0])


def returns_the_successes(event, context, shop):
    done = []
    for r in event["Records"]:
        try:
            shop.charge(r)
            done.append({"itemIdentifier": r["messageId"]})
        except ValueError:
            pass
    return {"batchItemFailures": done}


def charges_again_on_redelivery(event, context, shop):
    failed = []
    for r in event["Records"]:
        try:
            shop.charge(r, only_once=False)
        except ValueError:
            failed.append({"itemIdentifier": r["messageId"]})
    return {"batchItemFailures": failed}


def ignores_the_remaining_time(event, context, shop):
    return correct(event, None, shop)


def correct(event, context, shop):
    failed = []
    for r in event["Records"]:
        if context is not None and context.get_remaining_time_in_millis() < 2 * shop.seconds * 1000:
            failed.append({"itemIdentifier": r["messageId"]})  # not started: the next receive has the time for it
            continue
        try:
            shop.charge(r)
        except ValueError:
            failed.append({"itemIdentifier": r["messageId"]})
    return {"batchItemFailures": failed}


class Shop:
    """The payment service: it refuses "flaky" once, and takes `seconds` of the clock for a charge."""

    def __init__(self, clock, seconds):
        self.clock, self.seconds, self.charged, self.refused = clock, seconds, [], False

    def charge(self, record, only_once=True):
        self.clock.advance(seconds=self.seconds)
        if record["body"] == "flaky" and not self.refused:
            self.refused = True
            raise ValueError("try again")
        if not (only_once and record["body"] in self.charged):  # an idempotency key
            self.charged.append(record["body"])


def flow_test(handler, delivery, seconds):
    """Every order is charged exactly once, whatever the queue does."""
    with Flow(report_batch_item_failures=True, timeout=10, delivery=delivery) as f:
        shop = Shop(f.clock, seconds)
        f.on(lambda event, context: handler(event, context, shop))
        f.send("a", "flaky", "b", "c")
        f.story.check_results()
        f.story.check_flow()
        assert sorted(shop.charged) == ["a", "b", "c", "flaky"]


@pytest.mark.parametrize(
    "handler, delivery, seconds",
    [
        (reads_only_the_first_record, "after", 0),
        (returns_the_successes, "after", 0),
        (charges_again_on_redelivery, "twice", 0),
        (ignores_the_remaining_time, "after", 3),
    ],
)
def test_a_handler_with_a_planted_bug_fails_the_flow_test_and_the_right_one_passes(handler, delivery, seconds):
    flow_test(correct, delivery, seconds)
    with pytest.raises((AssertionError, MockError)):
        flow_test(handler, delivery, seconds)
