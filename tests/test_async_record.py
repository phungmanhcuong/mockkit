"""`record=True` with an aiobotocore client: a streaming body is awaited, kept in the recording and still there for
the code. A local HTTP server stands in for AWS."""

import asyncio
import json

import pytest
from aiobotocore.config import AioConfig
from aiobotocore.session import get_session

from mockkit import AwsMock, HttpMock

R = "us-east-1"


def record(service, stub, call):
    async def go(url):
        config = AioConfig(s3={"addressing_style": "path"})
        keys = {"aws_access_key_id": "x", "aws_secret_access_key": "x"}
        async with get_session().create_client(
            service, region_name=R, endpoint_url=url, config=config, **keys
        ) as client:
            return await call(client)

    with HttpMock([stub]) as aws, AwsMock(record=True) as m:
        return asyncio.run(go(aws.url)), m.recorded


@pytest.mark.parametrize("text", ["line 1\nline 2\n", ""])
def test_a_body_is_recorded_and_the_code_still_reads_it(text):
    async def call(s3):
        async with (await s3.get_object(Bucket="b", Key="k"))["Body"] as body:
            return await body.read(4), await body.read()

    parts, recorded = record("s3", {"path": "/b/k", "text": text}, call)
    assert b"".join(parts) == text.encode()
    assert [e["response"]["Body"] for e in recorded] == [text]
    with AwsMock(recorded):  # and it replays
        pass


def test_a_lambda_payload_is_recorded_as_json():
    async def call(lam):
        return json.loads(await (await lam.invoke(FunctionName="f"))["Payload"].read())

    stub = {"method": "POST", "path": "/2015-03-31/functions/f/invocations", "json": {"total": 1}}
    answer, recorded = record("lambda", stub, call)
    kept = recorded[0]["response"]["Payload"]
    assert answer == {"total": 1} and (kept if isinstance(kept, dict) else json.loads(kept)) == answer


def test_an_answer_without_a_body_is_recorded_as_before():
    async def call(ddb):
        return (await ddb.list_tables())["TableNames"]

    answer, recorded = record("dynamodb", {"method": "POST", "path": "/", "json": {"TableNames": ["t"]}}, call)
    assert answer == ["t"] and recorded[0]["response"] == {"TableNames": ["t"]}
