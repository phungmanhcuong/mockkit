"""Design H: "Offer an adapter for freezegun or time-machine so the code under test sees the same clock."

Neither library is a dependency, so these tests put a small stand-in in its place with the calls the two document:
`freeze_time(t).start()` gives an object with `move_to(t)`, and `.stop()` (https://github.com/spulec/freezegun);
`travel(t, tick=False).start()` gives one with `move_to(t)`, and `.stop()`
(https://time-machine.readthedocs.io/en/latest/usage.html). With the real libraries installed the tests use them."""

import importlib.util
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from flow_helper import Flow

from mockkit import Kit, MockError
from mockkit.rds import iam_token_problem

NOON = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
LIBRARIES = ("time_machine", "freezegun")


def stand_in(name, monkeypatch):
    """The library, with `time.time` as the one function it moves."""

    class Frozen:
        def __init__(self, destination, tick=False):
            assert tick is False
            self.at = destination

        def move_to(self, destination):
            self.at = destination

        def start(self):
            self.real, time.time = time.time, lambda: self.at.timestamp()
            return self

        def stop(self):
            time.time = self.real

    module = types.ModuleType(name)
    setattr(module, "travel" if name == "time_machine" else "freeze_time", Frozen)
    monkeypatch.setitem(sys.modules, name, module)


@pytest.fixture(params=LIBRARIES)
def library(request, monkeypatch):
    for name in LIBRARIES:
        if name != request.param:
            monkeypatch.setitem(sys.modules, name, None)  # not installed
        elif importlib.util.find_spec(name) is None:
            stand_in(name, monkeypatch)
    return request.param


def test_the_code_under_test_sees_the_clock_and_its_moves(library):
    kit = Kit(settle=0)
    kit.clock.set(NOON)
    before = time.time()
    with kit.clock.frozen() as clock:
        assert clock is kit.clock and time.time() == NOON.timestamp()
        kit.clock.advance(minutes=15)
        assert time.time() == (NOON + timedelta(minutes=15)).timestamp()
        kit.clock.set(NOON)
        assert time.time() == NOON.timestamp()
    assert abs(time.time() - before) < 60  # real time is back
    kit.clock.advance(minutes=1)
    assert abs(time.time() - before) < 60


def test_a_handler_sees_the_time_its_message_became_visible(library):
    seen = []
    with Flow() as f, f.clock.frozen():
        f.on(lambda event, context: seen.append(time.time()))
        f.send("late", DelaySeconds=900)
        f.clock.advance(minutes=15)
    assert seen == [900.0]


def test_an_iam_token_is_refused_sixteen_minutes_later(library):
    """The acceptance check of design H: made at t0, refused at t0 + 16 minutes."""
    kit = Kit(settle=0)
    kit.clock.set(NOON)
    token = (
        "db.example.com:3306/?Action=connect&DBUser=app&X-Amz-Date=20261220T120000Z&X-Amz-Expires=900"
        f"&X-Amz-Signature={'a' * 64}"
    )
    with kit.clock.frozen():
        assert iam_token_problem(token, "app", {}) is None
        kit.clock.advance(minutes=16)
        assert "expired" in iam_token_problem(token, "app", {})


def test_real_time_is_back_after_an_error(library):
    before = time.time()
    with pytest.raises(RuntimeError), Kit(settle=0).clock.frozen():
        raise RuntimeError("the test broke")
    assert abs(time.time() - before) < 60


def test_the_library_can_be_named(library):
    clock = Kit(settle=0).clock
    with clock.frozen(using=library):
        assert 0 < time.time() < 0.001  # the epoch, but not 0: see test_moto_hands_over_a_message_at_once
    other = next(n for n in LIBRARIES if n != library)
    with pytest.raises(MockError, match=f"{other} is not installed"), clock.frozen(using=other):
        pass
    with pytest.raises(MockError, match="time_machine, freezegun"), clock.frozen(using="sleep"):
        pass


def test_without_either_library_the_error_says_what_to_install(monkeypatch):
    for name in LIBRARIES:
        monkeypatch.setitem(sys.modules, name, None)
    with pytest.raises(MockError, match="install time-machine or freezegun"), Kit(settle=0).clock.frozen():
        pass


def test_the_signature_date_of_http_requests_counts_the_moved_time_once(library):
    """`time.time()` is the clock inside `frozen()`; adding the clock to it again would make 16 minutes 32."""
    kit = Kit(settle=0)
    kit.clock.advance(minutes=16)
    assert abs(kit.http.now() - (time.time() + 960)) < 5  # outside: the real time, moved on
    with kit.clock.frozen():
        assert kit.http.now() == kit.clock.timestamp() == 960


@pytest.mark.parametrize("start", [None, datetime(1970, 1, 1, tzinfo=timezone.utc), NOON])
def test_moto_hands_over_a_message_at_once(library, start, monkeypatch):
    """moto shows a message once "now" is later than 0, so at 1970-01-01 00:00:00 exactly there would be none. The
    clock itself, which event times read, stays where it was."""
    if (
        library in sys.modules and sys.modules[library].__spec__ is None
    ):  # the stand-in moves time.time only; moto asks datetime
        monkeypatch.setattr("moto.sqs.models.unix_time_millis", lambda: time.time() * 1000)
        monkeypatch.setattr("moto.sqs.models.unix_time", lambda: time.time())
    with Kit(moto=["sqs"], settle=0) as kit:
        queue, sqs = kit.queue("q", "us-east-1"), boto3.client("sqs", region_name="us-east-1")
        with kit.clock.frozen():
            if start:
                kit.clock.set(start)
            sqs.send_message(QueueUrl=queue, MessageBody="x")
            assert [m["Body"] for m in sqs.receive_message(QueueUrl=queue)["Messages"]] == ["x"]
        assert kit.clock.now() == (start or datetime(1970, 1, 1, tzinfo=timezone.utc))


@pytest.fixture
def moto_time(library, monkeypatch):
    """moto reads `datetime.now()`, which the stand-in does not move: give it the frozen `time.time()`."""
    from moto.sqs import models

    monkeypatch.setattr(models, "unix_time", lambda: time.time())
    monkeypatch.setattr(models, "unix_time_millis", lambda: time.time() * 1000)


def poll(f, out, **params):
    """A worker that polls until the queue is empty, in a thread: it must not hang the run."""

    def work():
        while got := f.sqs.receive_message(QueueUrl=f.url, **params).get("Messages"):
            out.append(got[0]["Body"])
            f.sqs.delete_message(QueueUrl=f.url, ReceiptHandle=got[0]["ReceiptHandle"])
        out.append("empty")

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    return worker


@pytest.mark.parametrize("wait", ["request", "queue"])
def test_long_polling_ends_while_the_time_stands_still(moto_time, wait):
    """ "If no messages are available and the wait time expires, the call does not return a message list"
    (https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ReceiveMessage.html)."""
    out = []
    with Flow(moto=["sqs"]) as f:
        f.clock.set(NOON)
        if wait == "queue":
            f.sqs.set_queue_attributes(QueueUrl=f.url, Attributes={"ReceiveMessageWaitTimeSeconds": "1"})
        with f.clock.frozen():
            f.sqs.send_message(QueueUrl=f.url, MessageBody="a")
            worker = poll(f, out, **({"WaitTimeSeconds": 1} if wait == "request" else {}))
            worker.join(10)
            hangs = worker.is_alive()
        worker.join(10)  # real time is back: also a hanging worker ends, inside the kit
    assert not hangs and out == ["a", "empty"]


def test_long_polling_gets_a_message_sent_while_it_waits(moto_time):
    out = []
    with Flow(moto=["sqs"]) as f:
        f.clock.set(NOON)
        with f.clock.frozen():
            worker = poll(f, out, WaitTimeSeconds=3)
            time.sleep(0.5)
            f.sqs.send_message(QueueUrl=f.url, MessageBody="late")
            worker.join(10)
        worker.join(10)
    assert out == ["late", "empty"]
