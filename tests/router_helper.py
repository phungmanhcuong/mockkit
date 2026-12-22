"""A story over moto, for the tests of the router: who gets a message is what moto's subscriptions, rules and
notifications say. Set-up is plain boto3 here, as a user's own fixture has it; the helpers have tests of their own."""

import json
from pathlib import Path

import boto3

from mockkit import Kit
from mockkit.story import Story

R = "eu-west-1"
ACCOUNT = "123456789012"
ALL = ("sns", "sqs", "s3", "events")


def arn(service, name):
    return f"arn:aws:{service}:{R}:{ACCOUNT}:{'function:' if service == 'lambda' else ''}{name}"


class Routes:
    """`seen` holds the events the handlers got, by the name given to `on`."""

    def __init__(self, *, moto=ALL, delivery="after", stubs=None):
        self.kit = Kit(settle=0, strict=False, moto=list(moto))
        self.delivery, self.stubs = delivery, stubs
        self.seen = []

    def __enter__(self):
        self.kit.__enter__()
        if self.stubs:
            self.kit.load_doc({"aws": self.stubs})
        self.story = Story(self.kit, Path("."), Path("."))
        self.story.delivery = self.delivery
        return self

    def __exit__(self, *exc):
        self.kit.__exit__(*exc)

    def client(self, service):
        return boto3.client(service, region_name=R)

    # -- set-up ------------------------------------------------------------------------------------------------------
    def queue(self, name, **attributes):
        return self.client("sqs").create_queue(QueueName=name, Attributes=attributes)["QueueUrl"]

    def topic(self, name="orders"):
        return self.client("sns").create_topic(Name=name)["TopicArn"]

    def subscribe(self, protocol, name, topic="orders", **attributes):
        self.client("sns").subscribe(
            TopicArn=arn("sns", topic), Protocol=protocol, Endpoint=arn(protocol, name), Attributes=attributes
        )

    def rule(self, name, pattern, *targets, bus="default", **more):
        events = self.client("events")
        events.put_rule(Name=name, EventBusName=bus, EventPattern=json.dumps(pattern), **more)
        entries = [t if isinstance(t, dict) else {"Arn": t} for t in targets]
        events.put_targets(
            Rule=name, EventBusName=bus, Targets=[{"Id": str(i), **t} for i, t in enumerate(entries, start=1)]
        )

    def notify(self, bucket="files", **config):
        self.client("s3").put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration=config)

    def bucket(self, name="files"):
        self.client("s3").create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": R})

    # -- the flow ----------------------------------------------------------------------------------------------------
    def on(self, source, name="handler", handler=None, **options):
        def wrapped(event, context):
            self.seen.append((name, event))
            return handler(event, context) if handler else None

        wrapped.__name__ = name
        self.story.on(source, f"{name} handles it", wrapped, **options)

    def when(self, fn):
        return self.story.when("something happens", fn)

    def publish(self, message, topic="orders", **attributes):
        values = {k: {"DataType": "String", "StringValue": v} for k, v in attributes.items()}
        return self.when(
            lambda: self.client("sns").publish(TopicArn=arn("sns", topic), Message=message, MessageAttributes=values)
        )

    def put_events(self, *entries):
        entries = [{"Source": "shop", "DetailType": "OrderPlaced", "Detail": "{}", **e} for e in entries]
        return self.when(lambda: self.client("events").put_events(Entries=entries))

    def put_object(self, *keys, bucket="files", body=b"12345"):
        s3 = self.client("s3")
        return self.when(lambda: [s3.put_object(Bucket=bucket, Key=k, Body=body) for k in keys])

    @property
    def events(self):
        return [event for _, event in self.seen]

    @property
    def bodies(self):
        return [r["body"] for e in self.events for r in e["Records"]]

    def left_in(self, queue):
        from moto.sqs.models import sqs_backends

        return [m.body for m in sqs_backends[ACCOUNT][R].queues[queue]._messages]
