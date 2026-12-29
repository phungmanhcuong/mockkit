"""0.11: one AWS service left to another tool (`leave=`, ini `mockkit_leave`), stubs for all the others."""

import boto3
import botocore.awsrequest
import pytest

from mockkit import Kit, MockError

R = "us-east-1"
SECRET = {"service": "secretsmanager", "operation": "GetSecretValue", "response": {"SecretString": "s"}}


@pytest.fixture
def other_tool():
    """What a simulator does: a handler of its own for one service. mockkit's handler is asked first."""

    def add(client, seen, service="textract"):
        def answer(model, params, **_):
            seen.append((model.name, params["body"]))
            return botocore.awsrequest.AWSResponse(None, 200, {}, None), {"DocumentMetadata": {"Pages": 7}}

        client.meta.events.register(f"before-call.{service}", answer)
        return client

    return add


def test_calls_to_the_service_reach_the_other_tool_and_the_rest_is_stubbed(other_tool):
    seen = []
    client = other_tool(boto3.client("textract", region_name=R), seen)
    with Kit(leave=["textract"]) as kit:
        kit.load_doc({"aws": [SECRET]})
        got = client.detect_document_text(Document={"Bytes": b"x"})
        assert got["DocumentMetadata"]["Pages"] == 7 and seen[0][0] == "DetectDocumentText"
        assert boto3.client("secretsmanager", region_name=R).get_secret_value(SecretId="k")["SecretString"] == "s"
        assert [c.target for c in kit.calls] == ["secretsmanager.GetSecretValue"]
        with kit.expect_no_stub("sqs.ListQueues"), pytest.raises(MockError, match=r"no stub for sqs\.ListQueues"):
            boto3.client("sqs", region_name=R).list_queues()


def test_without_leave_mockkit_takes_the_call(other_tool):
    seen = []
    client = other_tool(boto3.client("textract", region_name=R), seen)
    with Kit() as kit, kit.expect_no_stub(), pytest.raises(MockError, match="no stub for textract"):
        client.detect_document_text(Document={"Bytes": b"x"})
    assert seen == []


@pytest.mark.parametrize("more", [{"weather": "rough", "seed": 1}, {"policy": {"Statement": []}}])
def test_weather_permissions_and_limits_do_not_touch_a_left_service(other_tool, more):
    seen = []
    client = other_tool(boto3.client("sqs", region_name=R), seen, "sqs")
    with Kit(leave=["sqs"], **more):
        client.receive_message(QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/q", MaxNumberOfMessages=99)
    assert len(seen) == 1


def test_the_answer_of_the_other_tool_is_not_followed_either(other_tool):
    """A story would hand on a message that was never sent through mockkit."""
    seen, followed = [], []
    client = other_tool(boto3.client("sqs", region_name=R), seen, "sqs")
    for leave, expected in (([], ["sqs.SendMessage"]), (["sqs"], [])):
        followed.clear()
        with Kit(leave=leave) as kit:
            kit.aws.watchers.append(lambda service, op, *_: followed.append(f"{service}.{op}"))
            if not leave:
                kit.stub("sqs.SendMessage", {}, {"MessageId": "m"})
            client.send_message(QueueUrl="https://sqs.us-east-1.amazonaws.com/123456789012/q", MessageBody="x")
        assert followed == expected
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({"leave": "textract"}, "leave takes a list of services"),
        ({"leave": ["texttract"]}, "texttract"),
        ({"leave": ["sqs"], "moto": ["sqs"]}, "left to another tool"),
        ({"leave": ["sqs"], "simulators": ["sqs"]}, "left to another tool"),
    ],
)
def test_wrong_use_is_refused(given, said):
    with pytest.raises(MockError, match=said):
        Kit(**given)


def test_a_stub_or_an_answer_for_a_left_service_is_refused():
    kit = Kit(leave=["secretsmanager"])
    with pytest.raises(MockError, match=r"secretsmanager is left to another tool .*remove this stub"):
        kit.load_doc({"aws": [SECRET]})
    with pytest.raises(MockError, match="secretsmanager is left to another tool"):
        kit.answer("secretsmanager.GetSecretValue", lambda request: {})


def test_a_table_in_the_mock_file_of_a_left_service_is_refused(write):
    doc = {"resources": {"tables": {"t": {"key": "pk", "items": []}}}}
    with (
        pytest.raises(MockError, match="dynamodb is left to another tool"),
        Kit(write("m.json", doc), leave=["dynamodb"]),
    ):
        pass


def test_verify_says_that_it_cannot_see_these_calls():
    """times=0 would pass whatever the code did."""
    with Kit(leave=["textract"]) as kit, pytest.raises(MockError, match="mockkit does not see its calls"):
        kit.verify("textract.AnalyzeDocument", times=0)


def test_a_waiter_of_a_left_service_keeps_its_delay(monkeypatch, other_tool):
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    client = boto3.client("dynamodb", region_name=R)
    states = iter(["CREATING", "ACTIVE"])

    def answer(**_):
        return botocore.awsrequest.AWSResponse(None, 200, {}, None), {"Table": {"TableStatus": next(states)}}

    client.meta.events.register("before-call.dynamodb", answer)
    with Kit(leave=["dynamodb"]):
        client.get_waiter("table_exists").wait(TableName="t", WaiterConfig={"Delay": 3})
    assert slept == [3]


# -- in pytest -------------------------------------------------------------------------------------------------------
TEST = """
import boto3, pytest
{mark}
def test_x(mockkit):
    boto3.client("textract", region_name="us-east-1").detect_document_text(Document={{"Bytes": b"x"}})
"""


@pytest.mark.parametrize("how", ["marker", "ini"])
def test_the_marker_and_the_ini_setting(pytester, how):
    """With mockkit_offline a left call that nobody answers is still refused: it never reaches AWS."""
    ini = "[pytest]\nmockkit_offline = true\n"
    pytester.makeini(ini + ("mockkit_leave = textract sqs\n" if how == "ini" else ""))
    pytester.makepyfile(TEST.format(mark='@pytest.mark.mockkit(leave=["textract"])' if how == "marker" else ""))
    result = pytester.runpytest()
    result.stdout.fnmatch_lines(["*mockkit_offline: a real AWS call was refused*textract*"])


def test_the_marker_wins_over_the_ini_setting(pytester):
    pytester.makeini("[pytest]\nmockkit_offline = true\nmockkit_leave = textract\n")
    pytester.makepyfile(TEST.format(mark="@pytest.mark.mockkit(leave=[])"))
    pytester.runpytest().stdout.fnmatch_lines(["*no stub for textract.DetectDocumentText*"])


def test_cases_in_json_follow_the_ini_setting(pytester):
    pytester.makeini("[pytest]\nmockkit_offline = true\nmockkit_leave = secretsmanager\n")
    pytester.makepyfile(
        leave_app="""
        import boto3
        def read(event):
            return boto3.client("secretsmanager", region_name="us-east-1").get_secret_value(SecretId="k")
        """
    )
    pytester.path.joinpath("leave.cases.json").write_text(
        '{"call": "leave_app:read", "path": ["."], "cases": [{"name": "one", "input": [{}], "output": {}}]}'
    )
    result = pytester.runpytest()
    result.stdout.fnmatch_lines(["*mockkit_offline: a real AWS call was refused*secretsmanager*"])
