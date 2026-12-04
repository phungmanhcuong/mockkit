"""Worker sample app: reads a job from SQS, copies an S3 object, writes the result to DynamoDB.
The clients are made at import time."""

from __future__ import annotations

import json
import os

import boto3

sqs = boto3.client("sqs", region_name="ap-southeast-1")
s3 = boto3.client("s3", region_name="ap-southeast-1")
ddb = boto3.resource("dynamodb", region_name="ap-southeast-1")


def run_once() -> int:
    msgs = sqs.receive_message(QueueUrl=os.environ["JOBS_QUEUE"], MaxNumberOfMessages=1).get("Messages", [])
    for m in msgs:
        job = json.loads(m["Body"])
        body = s3.get_object(Bucket=os.environ["IN_BUCKET"], Key=job["key"])["Body"].read()
        s3.put_object(Bucket=os.environ["OUT_BUCKET"], Key=job["key"], Body=body.upper())
        ddb.Table(os.environ["JOBS_TABLE"]).put_item(Item={"pk": job["id"], "state": "done", "size": len(body)})
        sqs.delete_message(QueueUrl=os.environ["JOBS_QUEUE"], ReceiptHandle=m["ReceiptHandle"])
    return len(msgs)
