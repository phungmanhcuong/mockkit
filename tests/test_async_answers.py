"""Bug B1: clients of aiobotocore get a body they can await, and a stubbed error goes through their retry decision."""

import asyncio
import json

import boto3
import pytest
from aiobotocore.config import AioConfig
from aiobotocore.endpoint import AioEndpoint
from aiobotocore.response import StreamingBody
from aiobotocore.session import get_session
from botocore.config import Config
from botocore.exceptions import ClientError

from mockkit import AwsMock, Kit

R = "us-east-1"
BODY = {"service": "s3", "operation": "GetObject", "response": {"Body": "line 1\nline 2\n", "ContentLength": 14}}


def INVOKE(**kw):
    return {"service": "lambda", "operation": "Invoke", "response": {"Payload": {"total": 1}}, **kw}


def run(stubs, service, call, **config):
    async def go():
        async with get_session().create_client(service, region_name=R, config=AioConfig(**config)) as client:
            return await call(client)

    with AwsMock(stubs) as m:
        return asyncio.run(go()), len(m.calls)


async def get(s3):
    return (await s3.get_object(Bucket="b", Key="k"))["Body"]


def test_a_body_can_be_awaited():
    async def call(s3):
        body = await get(s3)
        assert isinstance(body, StreamingBody)  # aiobotocore's own class
        return [await body.read(6), await body.read(), await body.read()]

    assert run([BODY], "s3", call)[0] == [b"line 1", b"\nline 2\n", b""]


def test_a_body_works_as_a_context_manager_and_in_async_for():
    async def call(s3):
        async with await get(s3) as body:
            whole = await body.read()
        pieces = [c async for c in (await get(s3)).iter_chunks(5)]
        lines = [x async for x in (await get(s3)).iter_lines()]
        return whole, pieces, lines, [c async for c in await get(s3)]

    whole, pieces, lines, default = run([BODY], "s3", call)[0]
    assert whole == b"line 1\nline 2\n" and default == [whole]
    assert pieces == [b"line ", b"1\nlin", b"e 2\n"] and lines == [b"line 1", b"line 2"]


def test_a_lambda_payload_can_be_awaited():
    async def call(lam):
        return json.loads(await (await lam.invoke(FunctionName="f"))["Payload"].read())

    assert run([INVOKE()], "lambda", call)[0] == {"total": 1}


@pytest.mark.parametrize("kind,status", [("Event", 202), ("DryRun", 204)])
def test_the_empty_payload_of_an_event_and_a_dry_run_can_be_awaited(kind, status):
    async def call(lam):
        r = await lam.invoke(FunctionName="f", InvocationType=kind)
        return r["StatusCode"], await r["Payload"].read()

    assert run([INVOKE()], "lambda", call)[0] == (status, b"")


def test_the_answer_of_a_function_has_an_async_body_too():
    kit = Kit(settle=0)
    kit.answer("s3.GetObject", lambda request: {"Body": request["Key"]})

    async def go():
        async with get_session().create_client("s3", region_name=R) as s3:
            return await (await get(s3)).read()

    with kit:
        assert asyncio.run(go()) == b"k"


def error(code, **kw):
    return {"service": "dynamodb", "operation": "ListTables", "error": {"code": code}, **kw}


OK = {"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["t"]}}
MODES = [
    {"mode": "standard", "total_max_attempts": 3},
    {"mode": "adaptive", "total_max_attempts": 3},
    {"mode": "legacy", "total_max_attempts": 3},
]


@pytest.mark.parametrize("retries", MODES, ids=lambda r: r["mode"])
def test_a_throttle_then_an_answer_succeeds_on_the_second_try(retries):
    async def call(ddb):
        return await ddb.list_tables()

    r, calls = run([error("ThrottlingException", times=1), OK], "dynamodb", call, retries=retries)
    assert r["TableNames"] == ["t"] and calls == 2
    assert r["ResponseMetadata"]["RetryAttempts"] == 1


@pytest.mark.parametrize("retries", MODES, ids=lambda r: r["mode"])
def test_an_error_that_stays_is_raised_after_the_last_try_without_a_wait(retries, monkeypatch):
    async def wait(self, seconds):
        raise AssertionError(f"a real wait of {seconds} s")

    monkeypatch.setattr(AioEndpoint, "_sleep", wait)

    async def call(ddb):
        with pytest.raises(ClientError) as e:
            await ddb.list_tables()
        return e.value.response

    r, calls = run([error("ServiceUnavailable")], "dynamodb", call, retries=retries)
    assert calls == 3 and r["ResponseMetadata"]["RetryAttempts"] == 2
    assert r["Error"]["Code"] == "ServiceUnavailable"


def test_an_error_the_sdk_does_not_retry_is_raised_at_once():
    async def call(ddb):
        with pytest.raises(ddb.exceptions.ResourceNotFoundException):
            await ddb.list_tables()

    stub = error("ResourceNotFoundException")
    assert run([stub], "dynamodb", call)[1] == 1


def test_the_call_log_shows_each_try_and_the_backoff_not_slept():
    async def go():
        config = AioConfig(retries=MODES[2])
        async with get_session().create_client("dynamodb", region_name=R, config=config) as ddb:
            with pytest.raises(ClientError):
                await ddb.list_tables()

    with Kit(settle=0) as kit:
        kit.load_doc({"aws": [error("ThrottlingException")]})
        asyncio.run(go())
        assert [c.attempt for c in kit.calls] == [1, 2, 3]
        waited = [c.waited for c in kit.calls]
        assert waited[0] == 0 < waited[1] < waited[2]


@pytest.mark.parametrize("retries", MODES, ids=lambda r: r["mode"])
@pytest.mark.parametrize("client", ["async", "boto3"])
def test_a_backoff_of_no_seconds_is_still_a_retry(retries, client, monkeypatch):
    """The backoff is a random part of a longest wait and can be 0: that means "again, now", not "do not retry"."""
    monkeypatch.setattr("random.random", lambda: 0.0)  # legacy mode (not for DynamoDB, whose backoff is fixed)
    monkeypatch.setattr("botocore.retries.standard.ExponentialBackoff.delay_amount", lambda self, context: 0.0)
    throttle = {"service": "sqs", "operation": "ListQueues", "error": {"code": "ThrottlingException"}, "times": 1}
    stubs = [throttle, {"service": "sqs", "operation": "ListQueues", "response": {}}]
    if client == "async":

        async def call(sqs):
            return await sqs.list_queues()

        assert run(stubs, "sqs", call, retries=retries)[1] == 2
        return
    with AwsMock(stubs) as m:
        boto3.client("sqs", region_name=R, config=Config(retries=retries)).list_queues()
    assert len(m.calls) == 2
