"""Small services for the weather tests: for each effect one with the bug it finds, and the same one done right.
Nothing here knows about mockkit."""

import functools
import json

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.config import Config
from botocore.exceptions import ClientError

R = "us-east-1"
URL = f"https://sqs.{R}.amazonaws.com/123456789012/"


@functools.cache
def _client(service):
    return boto3.client(service, region_name=R)


def _table(name):
    return _dynamodb().Table(name)


@functools.cache
def _dynamodb():
    return boto3.resource("dynamodb", region_name=R)


def send_one(queue, body):
    _client("sqs").send_message(QueueUrl=URL + queue, MessageBody=body)


# -- duplicate: a payment is taken for each message ------------------------------------------------------------------
class Payments:
    def __init__(self):
        self.taken = []

    def charge(self, event, context=None):
        for amount in _bodies(event):
            self.taken.append(amount)

    def charge_once(self, event, context=None):
        for amount in _bodies(event):
            if amount not in self.taken:
                self.taken.append(amount)


def _bodies(event):
    """What was sent, whatever service delivers it."""
    if "Records" not in event:
        return [json.dumps(event.get("detail", event))]
    return [r["body"] if "body" in r else r["Sns"]["Message"] if "Sns" in r else r["s3"] for r in event["Records"]]


# -- reorder: the last status wins -----------------------------------------------------------------------------------
class Orders:
    def __init__(self):
        self.status, self.version = None, 0

    def follow(self, event, context=None):
        for body in _bodies(event):
            self.status = json.loads(body)["status"]

    def follow_versions(self, event, context=None):
        for change in map(json.loads, _bodies(event)):
            if change["version"] > self.version:
                self.status, self.version = change["status"], change["version"]


class Files:
    """The size of the latest version of a file, from S3 events."""

    def __init__(self):
        self.size, self.sequencer = None, ""

    def follow(self, event, context=None):
        for r in event["Records"]:
            self.size = r["s3"]["object"]["size"]

    def follow_sequencer(self, event, context=None):
        for r in event["Records"]:
            if r["s3"]["object"]["sequencer"] > self.sequencer:
                self.size, self.sequencer = r["s3"]["object"]["size"], r["s3"]["object"]["sequencer"]


# -- stale_read: what was just written is read back ------------------------------------------------------------------
def rename(name, **read):
    users = _table("users")
    users.get_item(Key={"pk": "ann"}, **read)
    users.update_item(
        Key={"pk": "ann"},
        UpdateExpression="SET #n = :n",
        ExpressionAttributeNames={"#n": "name"},
        ExpressionAttributeValues={":n": name},
    )
    return users.get_item(Key={"pk": "ann"}, **read)["Item"]["name"]


def rename_consistent(name):
    return rename(name, ConsistentRead=True)


# -- partial_batch: five batches -------------------------------------------------------------------------------------
def save(items, resend=True):
    left = {"items": [{"PutRequest": {"Item": {"pk": {"S": i}}}} for i in items]}
    dynamodb = _client("dynamodb")
    while left:
        left = dynamodb.batch_write_item(RequestItems=left)["UnprocessedItems"]
        if not resend:
            return


def load(items, resend=True):
    left, found = {"items": {"Keys": [{"pk": {"S": i}} for i in items], "ConsistentRead": True}}, []
    dynamodb = _client("dynamodb")
    while left:
        answer = dynamodb.batch_get_item(RequestItems=left)
        found += [i["pk"]["S"] for i in answer["Responses"].get("items", [])]
        left = answer["UnprocessedKeys"] if resend else {}
    return sorted(found)


def _resend(send, entries, resend):
    while entries:
        failed = {f["Id"] for f in send(entries).get("Failed", [])}
        entries = [e for e in entries if e["Id"] in failed] if resend else []


def send(bodies, resend=True):
    entries = [{"Id": str(n), "MessageBody": b} for n, b in enumerate(bodies)]
    sqs = _client("sqs")
    _resend(lambda e: sqs.send_message_batch(QueueUrl=URL + "jobs", Entries=e), entries, resend)


def publish(texts, resend=True):
    entries = [{"Id": str(n), "Message": t} for n, t in enumerate(texts)]
    sns, topic = _client("sns"), f"arn:aws:sns:{R}:123456789012:news"
    _resend(lambda e: sns.publish_batch(TopicArn=topic, PublishBatchRequestEntries=e), entries, resend)


def emit(texts, resend=True):
    entries = [{"Source": "shop", "DetailType": "Sold", "Detail": json.dumps({"text": t})} for t in texts]
    bus = _client("events")
    while entries:
        results = bus.put_events(Entries=entries)["Entries"]
        entries = [e for e, r in zip(entries, results, strict=True) if "ErrorCode" in r] if resend else []


# -- throttle: a client that never tries again -----------------------------------------------------------------------
def count_users(dynamodb=None):
    return (dynamodb or _client("dynamodb")).scan(TableName="users", ConsistentRead=True)["Count"]


def count_users_no_retry():
    return count_users(_no_retry())


@functools.cache
def _no_retry():
    return boto3.client("dynamodb", region_name=R, config=Config(retries={"total_max_attempts": 1}))


def count_users_own_retry():
    try:
        return count_users_no_retry()
    except ClientError as e:
        if e.response["Error"]["Code"] != "ProvisionedThroughputExceededException":
            raise
        return count_users_no_retry()


# -- fewer_messages: a worker empties a queue ------------------------------------------------------------------------
def drain(until_empty=True):
    sqs, done = _client("sqs"), []
    while True:
        got = sqs.receive_message(QueueUrl=URL + "jobs", MaxNumberOfMessages=10).get("Messages", [])
        for m in got:
            done.append(m["Body"])
            sqs.delete_message(QueueUrl=URL + "jobs", ReceiptHandle=m["ReceiptHandle"])
        if len(got) < (1 if until_empty else 10):  # the bug: fewer than ten is taken for the end
            return sorted(done)


# -- empty_page: a search with a filter ------------------------------------------------------------------------------
def paid_orders(operation="query", follow_key=True):
    table, found, more = _table("orders"), [], {}
    ask = {"FilterExpression": Attr("paid").eq(True), "ConsistentRead": True}
    if operation == "query":
        ask["KeyConditionExpression"] = Key("pk").eq("ann")
    while True:
        page = getattr(table, operation)(**ask, **more)
        found += [i["sk"] for i in page["Items"]]
        if "LastEvaluatedKey" not in page or not (page["Items"] or follow_key):  # the bug: an empty page is the end
            return sorted(found)
        more = {"ExclusiveStartKey": page["LastEvaluatedKey"]}
