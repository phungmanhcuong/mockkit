"""One consumer behind mockkit's flow engine, for the tests of the poller, FIFO queues, delays and the clock."""

import itertools
import json
from pathlib import Path

import boto3

from mockkit import Kit
from mockkit.story import Story

R = "us-east-1"
URL = f"https://sqs.{R}.amazonaws.com/123456789012/"


class Flow:
    """A kit and a story. Without moto, SendMessage answers with a fresh MessageId each time (m-1, m-2, ...).
    `calls` holds the bodies of the records of every event the handler got; `events` the events."""

    def __init__(self, queue="orders", *, moto=(), delivery="after", **options):
        self.kit = Kit(settle=0, strict=False, moto=list(moto))
        self.queue, self.options, self.delivery = queue, options, delivery
        self.calls, self.events = [], []
        self._ids = itertools.count(1)
        if not moto:
            ids = self._ids
            self.kit.answer("sqs.SendMessage", lambda r: {"MessageId": f"m-{next(ids)}"}, lenient=True)
            self.kit.answer("sns.Publish", lambda r: {"MessageId": f"s-{next(ids)}"}, lenient=True)

    def __enter__(self):
        self.kit.__enter__()
        self.story = Story(self.kit, Path("."), Path("."))
        self.story.delivery = self.delivery
        self.url = self.kit.queue(self.queue, region=R) if self.kit.aws.moto else URL + self.queue
        return self

    def __exit__(self, *exc):
        self.kit.__exit__(*exc)

    @property
    def clock(self):
        return self.kit.clock

    def on(self, handler=None, source=None, **options):
        def wrapped(event, context):
            self.events.append(json.loads(json.dumps(event)))
            if "Records" in event and "body" in event["Records"][0]:
                self.calls.append([r["body"] for r in event["Records"]])
            return handler(event, context) if handler else None

        self.story.on(source or self.queue, "the worker handles orders", wrapped, **{**self.options, **options})

    @property
    def sqs(self):
        return boto3.client("sqs", region_name=R)

    def _send(self, bodies, params):
        for body in bodies:
            self.sqs.send_message(QueueUrl=self.url, MessageBody=body, **params)

    def send(self, *bodies, **params):
        """The step that sends the messages, as a user writes it."""
        return self.story.when("orders are placed", self._send, bodies, params)

    def in_moto(self):
        """What moto still holds: the bodies, whether they are visible or not."""
        from moto.sqs.models import sqs_backends

        return [m.body for m in sqs_backends["123456789012"][R].queues[self.queue]._messages]


def attributes(event, name):
    return [r["attributes"].get(name) for r in event["Records"]]
