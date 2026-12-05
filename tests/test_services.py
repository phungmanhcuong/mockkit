"""0.7: the common AWS services. Answers checked for type and field names only, event streams, waiters without
sleep, the retry count, and the small fixes found by walking every operation."""

import asyncio
import json
import time

import boto3
import pytest
from botocore.exceptions import ClientError, EventStreamError

from mockkit import MockError
from mockkit.aws import AwsMock

R = "ap-southeast-1"
MSG = [{"role": "user", "content": [{"text": "hi"}]}]


def c(name, **kw):
    return boto3.client(name, region_name=R, **kw)


def S(service, operation, response=None, **kw):
    e = {"service": service, "operation": operation, **kw}
    if response is not None:
        e["response"] = response
    return e


# -- answers: type and field names only -----------------------------------------------------------------------
def test_an_answer_may_hold_a_value_botocore_would_refuse_in_a_request():
    """Real Kinesis answers FailedRecordCount 0; the model says min 1 because requests and answers share shapes."""
    ok = {"FailedRecordCount": 0, "Records": [{"SequenceNumber": "1", "ShardId": "s"}]}
    with AwsMock([S("kinesis", "PutRecords", ok)]):
        r = c("kinesis").put_records(StreamName="s", Records=[{"Data": b"x", "PartitionKey": "p"}])
    assert r["FailedRecordCount"] == 0


def test_an_answer_needs_only_the_fields_the_code_reads():
    stubs = [
        S("stepfunctions", "DescribeExecution", {"status": "SUCCEEDED"}),  # the model requires 3 more fields
        S("sts", "AssumeRole", {"Credentials": {"AccessKeyId": "A"}}),  # the model says 16 characters at least
    ]
    with AwsMock(stubs):
        assert c("stepfunctions").describe_execution(executionArn="arn:x")["status"] == "SUCCEEDED"
        r = c("sts").assume_role(RoleArn="arn:aws:iam::123456789012:role/r", RoleSessionName="xx")
        assert r["Credentials"]["AccessKeyId"] == "A"


@pytest.mark.parametrize(
    "service, operation, response, needle",
    [
        ("stepfunctions", "DescribeExecution", {"statsu": "SUCCEEDED"}, 'Unknown parameter in response: "statsu"'),
        ("stepfunctions", "DescribeExecution", {"status": 5}, "Invalid type for parameter response.status"),
        ("sqs", "ReceiveMessage", {"Messages": {"Body": "x"}}, "Invalid type for parameter response.Messages"),
        ("sqs", "ReceiveMessage", {"Messages": [{"Body": 1}]}, "response.Messages[0].Body"),
        ("kinesis", "PutRecords", {"FailedRecordCount": "0"}, "Invalid type"),
        ("s3", "HeadObject", {"LastModified": "not a time"}, "response.LastModified"),
        ("sqs", "GetQueueAttributes", {"Attributes": {"A": 1}}, "response.Attributes.A"),
        (
            "bedrock-runtime",
            "Converse",
            {"output": {"message": {"role": "assistant", "content": [{"text": "a", "image": {}}]}}},
            "one key",
        ),
    ],
)
def test_a_wrong_type_or_an_unknown_field_is_still_refused_at_load(service, operation, response, needle):
    with pytest.raises(MockError) as e:
        AwsMock([S(service, operation, response)])
    assert needle in str(e.value)
    assert "does not fit the botocore shape" in str(e.value)


def test_a_document_field_takes_any_json():
    out = {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": "t", "name": "n", "input": {"a": [1, {"b": None}]}}}],
            }
        }
    }
    with AwsMock([S("bedrock-runtime", "Converse", out)]):
        r = c("bedrock-runtime").converse(modelId="m", messages=MSG)
    assert r["output"]["message"]["content"][0]["toolUse"]["input"] == {"a": [1, {"b": None}]}


# -- event streams -------------------------------------------------------------------------------------------
EVENTS = [
    {"contentBlockDelta": {"delta": {"text": "hi"}, "contentBlockIndex": 0}},
    {"messageStop": {"stopReason": "end_turn"}},
]


def converse_stream():
    return c("bedrock-runtime").converse_stream(modelId="m", messages=MSG)["stream"]


def test_an_event_stream_is_a_list_of_events_read_once():
    with AwsMock([S("bedrock-runtime", "ConverseStream", {"stream": EVENTS})]):
        stream = converse_stream()
        got = list(stream)
        assert got[0]["contentBlockDelta"]["delta"]["text"] == "hi" and len(got) == 2
        assert list(stream) == [], "a real stream cannot be read twice"
        again = converse_stream()  # the stub itself is not used up or changed: the next call gets a new stream
        assert len(list(again)) == 2


def test_a_closed_event_stream_gives_nothing_more():
    with AwsMock([S("bedrock-runtime", "ConverseStream", {"stream": EVENTS})]):
        stream = converse_stream()
        first = next(iter(stream))
        stream.close()
        assert first["contentBlockDelta"] and list(stream) == []


def test_an_exception_event_raises_when_it_is_reached():
    events = [EVENTS[0], {"throttlingException": {"message": "slow down"}}]
    with AwsMock([S("bedrock-runtime", "ConverseStream", {"stream": events})]):
        got = []
        with pytest.raises(EventStreamError) as e:
            for ev in converse_stream():
                got.append(ev)
    assert len(got) == 1
    assert e.value.response["Error"] == {"Code": "throttlingException", "Message": "slow down"}


def test_blob_events_and_other_services():
    stubs = [
        S(
            "bedrock-runtime",
            "InvokeModelWithResponseStream",
            {"body": [{"chunk": {"bytes": {"a": 1}}}], "contentType": "application/json"},
        ),
        S("s3", "SelectObjectContent", {"Payload": [{"Records": {"Payload": "YQ=="}}, {"End": {}}]}),
        S(
            "lambda",
            "InvokeWithResponseStream",
            {"StatusCode": 200, "EventStream": [{"PayloadChunk": {"Payload": "YQ=="}}, {"InvokeComplete": {}}]},
        ),
    ]
    with AwsMock(stubs) as m:
        r = c("bedrock-runtime").invoke_model_with_response_stream(modelId="m", body=b"{}")
        assert r["contentType"] == "application/json"
        assert json.loads(next(iter(r["body"]))["chunk"]["bytes"]) == {"a": 1}
        sel = c("s3").select_object_content(
            Bucket="b", Key="k", Expression="select 1", ExpressionType="SQL",
            InputSerialization={"CSV": {}}, OutputSerialization={"CSV": {}},
        )  # fmt: skip
        assert [e for e in sel["Payload"]][0]["Records"]["Payload"] == b"a"
        lam = c("lambda").invoke_with_response_stream(FunctionName="f")
        assert [list(e)[0] for e in lam["EventStream"]] == ["PayloadChunk", "InvokeComplete"]
        assert m.unused() == []


@pytest.mark.parametrize(
    "stream, needle",
    [
        ({"messageStop": {}}, "write a list of events"),
        ([{"messageStop": {}, "metadata": {}}], "one key"),
        ([{"mesageStop": {}}], "mesageStop"),
        ([{"messageStop": {"stopReason": 5}}], "stream[0].messageStop.stopReason"),
        ("text", "write a list of events"),
    ],
)
def test_a_wrong_event_stream_is_refused_at_load(stream, needle):
    with pytest.raises(MockError) as e:
        AwsMock([S("bedrock-runtime", "ConverseStream", {"stream": stream})])
    assert needle in str(e.value)


def test_an_event_stream_answer_function_and_a_missing_stream():
    with AwsMock([S("bedrock-runtime", "ConverseStream", {})]):
        r = c("bedrock-runtime").converse_stream(modelId="m", messages=MSG)
        assert "stream" not in r  # as any other field the stub leaves out


def test_the_suggested_stub_for_a_stream_lists_the_event_names():
    with AwsMock([]) as m, pytest.raises(MockError):
        converse_stream()
    todo = m.suggested[0]["response"]["$todo"]
    assert "stream[" in todo and "contentBlockDelta" in todo and "a list of events" in todo


def test_async_clients_get_an_async_event_stream():
    from aiobotocore.session import get_session

    async def go():
        async with get_session().create_client("bedrock-runtime", region_name=R) as b:
            r = await b.converse_stream(modelId="m", messages=MSG)
            got = [e async for e in r["stream"]]
            r2 = await b.converse_stream(modelId="m", messages=MSG)
            with pytest.raises(NotImplementedError):
                for _ in r2["stream"]:  # aiobotocore's stream refuses a plain `for` too
                    pass
            return got

    with AwsMock([S("bedrock-runtime", "ConverseStream", {"stream": EVENTS})]):
        assert len(asyncio.run(go())) == 2


# -- waiters -------------------------------------------------------------------------------------------------
TWO_TRIES = [
    S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "CREATING"}}, times=1),
    S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "ACTIVE"}}),
]


def test_a_waiter_does_not_sleep_between_tries():
    with AwsMock(TWO_TRIES) as m:
        start = time.monotonic()
        c("dynamodb").get_waiter("table_exists").wait(TableName="t")  # its own delay is 20 s
        assert time.monotonic() - start < 5 and len(m.calls) == 2


def test_a_waiter_still_gives_up_after_max_attempts_and_a_bad_delay_still_fails():
    from botocore.exceptions import WaiterError

    with AwsMock([S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "CREATING"}})]) as m:
        with pytest.raises(WaiterError):
            c("dynamodb").get_waiter("table_exists").wait(TableName="t", WaiterConfig={"Delay": 30, "MaxAttempts": 3})
        assert len(m.calls) == 3
        with pytest.raises((TypeError, ValueError)):
            c("dynamodb").get_waiter("table_exists").wait(TableName="t", WaiterConfig={"Delay": "10"})
        with pytest.raises((TypeError, ValueError)):
            c("dynamodb").get_waiter("table_exists").wait(TableName="t", WaiterConfig={"Delay": -5})


def test_an_async_waiter_does_not_sleep_either():
    from aiobotocore.session import get_session

    async def go():
        async with get_session().create_client("dynamodb", region_name=R) as d:
            await d.get_waiter("table_exists").wait(TableName="t")

    with AwsMock(TWO_TRIES):
        start = time.monotonic()
        asyncio.run(go())
        assert time.monotonic() - start < 5


def test_a_waiter_keeps_its_delay_while_recording_and_with_no_mock():
    from mockkit.aws import _waiter_config

    assert _waiter_config({"TableName": "t"}) == {"TableName": "t"}  # no mock: untouched
    with AwsMock([]):
        assert _waiter_config({"WaiterConfig": {"MaxAttempts": 2}})["WaiterConfig"] == {"MaxAttempts": 2, "Delay": 0}
        with AwsMock(record=True):  # real answers take real time
            assert _waiter_config({"TableName": "t"}) == {"TableName": "t"}


# -- small fixes ---------------------------------------------------------------------------------------------
def test_retry_attempts_is_reported_as_botocore_does():
    from botocore.config import Config

    throttle = {"code": "ThrottlingException"}
    with AwsMock([S("dynamodb", "GetItem", error=throttle, times=1), S("dynamodb", "GetItem", {})]):
        r = c("dynamodb").get_item(TableName="t", Key={"pk": {"S": "a"}})
    assert r["ResponseMetadata"]["RetryAttempts"] == 1
    with AwsMock([S("dynamodb", "GetItem", error=throttle)]) as m:
        cl = c("dynamodb", config=Config(retries={"total_max_attempts": 3, "mode": "standard"}))
        with pytest.raises(ClientError) as e:
            cl.get_item(TableName="t", Key={"pk": {"S": "a"}})
    assert len(m.calls) == 3 and e.value.response["ResponseMetadata"]["RetryAttempts"] == 2


def test_batch_writer_works_with_an_empty_answer():
    """boto3 reads `UnprocessedItems` without a default; AWS always sends it."""
    with AwsMock(
        [S("dynamodb", "BatchWriteItem", {}), S("dynamodb", "BatchGetItem", {"Responses": {"t": []}}, plain=True)]
    ) as m:
        with boto3.resource("dynamodb", region_name=R).Table("t").batch_writer() as b:
            b.put_item(Item={"pk": "a"})
        r = c("dynamodb").batch_get_item(RequestItems={"t": {"Keys": [{"pk": {"S": "a"}}]}})
        assert r["UnprocessedKeys"] == {} and len(m.calls) == 2
    keep = {"UnprocessedItems": {"t": [{"DeleteRequest": {"Key": {"pk": {"S": "a"}}}}]}}
    with AwsMock([S("dynamodb", "BatchWriteItem", keep)]):
        r = c("dynamodb").batch_write_item(RequestItems={"t": [{"DeleteRequest": {"Key": {"pk": {"S": "a"}}}}]})
        assert r == {**keep, "ResponseMetadata": r["ResponseMetadata"]}, "what the stub says is never replaced"


def test_a_fixture_named_before_mockkit_runs_with_the_mocks_on(pytester):
    """`def test(app, mockkit)`: pytest sets up `app` first. In 0.6 its AWS call went out unmocked."""
    pytester.makeini("[pytest]\nmockkit_offline = true\n")
    pytester.makepyfile(
        """
        import boto3, os, pytest

        @pytest.fixture
        def app():
            return boto3.client("sqs", region_name="us-east-1").list_queues()["QueueUrls"], os.environ.get("X")

        @pytest.mark.mockkit("m.json", env={"X": "1"})
        def test_named_after(app, mockkit):
            assert app == (["u"], "1") and mockkit.calls
        """
    )
    pytester.makefile(".json", m=json.dumps({"aws": [S("sqs", "ListQueues", {"QueueUrls": ["u"]})]}))
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=1)


def test_offline_gives_a_fake_account_id(pytester):
    pytester.makeini("[pytest]\nmockkit_offline = true\n")
    pytester.makepyfile(
        """
        import boto3, os, pytest
        from botocore.config import Config

        @pytest.mark.mockkit("m.json")
        def test_required_mode():
            assert os.environ["AWS_ACCOUNT_ID"] == "123456789012"
            cfg = Config(account_id_endpoint_mode="required")
            boto3.client("dynamodb", region_name="us-east-1", config=cfg).list_tables()
        """
    )
    pytester.makefile(".json", m=json.dumps({"aws": [S("dynamodb", "ListTables", {"TableNames": []})]}))
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=1)
