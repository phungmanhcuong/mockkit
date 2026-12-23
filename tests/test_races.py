"""`mockkit.together` and `mockkit.meet`: a race that happens in every run."""

import asyncio
import sys
import threading

import boto3
import pytest
import requests
from botocore.exceptions import ClientError

from mockkit import Kit, MockError


def counter_kit(**options):
    return Kit(moto=["dynamodb"], settle=0, **options)


def add_one(_=None):
    """Read, then write: two of them at the same moment lose one count."""
    table = boto3.resource("dynamodb").Table("t")
    n = table.get_item(Key={"pk": "n"})["Item"]["n"]
    table.put_item(Item={"pk": "n", "n": n + 1})
    return int(n)


@pytest.mark.parametrize("run", range(3))
def test_meet_makes_the_lost_update_happen_every_time(run):
    with counter_kit() as kit:
        kit.table("t", {"pk": "n", "n": 0})
        kit.meet("dynamodb.GetItem", 4)
        assert kit.together(4, add_one) == [0, 0, 0, 0]
        assert kit.items("t") == [{"pk": "n", "n": 1}]
        assert add_one() == 1  # later calls do not wait


def test_meet_holds_stubs_and_only_the_calls_that_match():
    with Kit(settle=0) as kit:
        kit.load_doc(
            {"aws": [{"service": "ssm", "operation": "GetParameter", "response": {"Parameter": {"Value": "v"}}}]}
        )
        kit.meet("ssm.GetParameter", 2, match={"Name": "/a"})
        ssm = boto3.client("ssm")
        ssm.get_parameter(Name="/b")  # another name: not held, not counted
        kit.together(2, lambda n: ssm.get_parameter(Name="/a"))


def test_meet_holds_web_requests():
    with Kit(settle=0) as kit:
        kit.load_doc({"http": [{"method": "POST", "path": "/labels", "json": {"label": "L"}}]})
        kit.meet("POST /labels", 3)
        assert [r.json() for r in kit.together(3, lambda n: requests.post(kit.url + "/labels", timeout=9))] == [
            {"label": "L"}
        ] * 3


def test_a_meeting_too_few_come_to_fails_the_test_and_says_so():
    with pytest.raises(MockError, match=r"meet: 1 of the 2 calls to dynamodb.GetItem came within 0.1 s"):
        with counter_kit() as kit:
            kit.table("t", {"pk": "n", "n": 0})
            kit.meet("dynamodb.GetItem", 2, timeout=0.1)
            add_one()
    with pytest.raises(MockError, match="meet: 0 of the 2 calls to dynamodb.GetItem came, so"):
        with counter_kit() as kit:
            kit.table("t")
            kit.meet("dynamodb.GetItem", 2)


def test_meet_refuses_an_event_loop_and_a_single_call():
    async def main():
        add_one()

    with pytest.raises(MockError, match="cannot hold a call made in an event loop"):
        with counter_kit() as kit:
            kit.table("t", {"pk": "n", "n": 0})
            kit.meet("dynamodb.GetItem", 2)
            asyncio.run(main())
    with pytest.raises(ValueError, match="two calls or more"):
        counter_kit().meet("dynamodb.GetItem", 1)


def test_together_returns_values_in_order_and_starts_them_at_once():
    gate = threading.Barrier(3)

    def one(n):
        gate.wait(5)  # passes only when all three run at the same moment
        return n * n

    kit = Kit(settle=0)
    assert kit.together(3, one) == [0, 1, 4]
    assert kit.together(lambda: "a", lambda: "b") == ["a", "b"]


def test_together_raises_the_first_error_when_all_have_ended():
    ended = []

    def one(n):
        if n:
            raise ValueError(f"caller {n}")
        ended.append(n)

    with pytest.raises(ValueError, match="caller 1") as e:
        Kit(settle=0).together(3, one)
    assert ended == [0]
    notes = getattr(e.value, "__notes__", None)  # Python 3.11 and later
    assert notes is None or any("caller 2 raised ValueError" in n for n in notes)


def test_together_names_callers_that_never_end():
    stop = threading.Event()
    with pytest.raises(MockError, match=r"caller\(s\) \[1\] still run after 0.2 s"):
        Kit(settle=0).together(lambda: None, stop.wait, timeout=0.2)
    stop.set()


@pytest.mark.parametrize("calls", [(), (1, print), (print,), (3,), (3, print, print), (True, print)])
def test_together_refuses_what_is_no_race(calls):
    with pytest.raises(TypeError, match="together"):
        Kit(settle=0).together(*calls)


def test_of_several_conditional_writes_one_wins():
    """As on DynamoDB and S3. moto alone checks the condition first and writes then: two callers could both win."""
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        with Kit(moto=["dynamodb", "s3"], settle=0) as kit:
            table, _ = kit.table("t", {"pk": "x"}), kit.bucket("docs")
            s3 = boto3.client("s3")

            def won(write, request):
                try:
                    write(**request)
                except ClientError:
                    return 0
                return 1

            for r in range(12):
                update = {
                    "Key": {"pk": "x"},
                    "UpdateExpression": f"SET r{r} = :v",
                    "ConditionExpression": f"attribute_not_exists(r{r})",
                    "ExpressionAttributeValues": {":v": 1},
                }
                new = {"Bucket": "docs", "Key": str(r), "Body": b"", "IfNoneMatch": "*"}
                assert sum(kit.together(8, lambda n, u=update: won(table.update_item, u))) == 1
                assert sum(kit.together(8, lambda n, o=new: won(s3.put_object, o))) == 1
    finally:
        sys.setswitchinterval(before)


def test_moto_answers_these_services_one_request_after_the_other(monkeypatch):
    """The same without luck: moto is made slow, and no second request may come in meanwhile."""
    from moto.dynamodb.models import DynamoDBBackend

    inside, most = [], []
    real = DynamoDBBackend.put_item

    def slow(self, *args, **kwargs):
        inside.append(1)
        most.append(len(inside))
        threading.Event().wait(0.02)
        inside.pop()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(DynamoDBBackend, "put_item", slow)
    with counter_kit() as kit:
        kit.table("t")
        kit.together(4, lambda n: boto3.client("dynamodb").put_item(TableName="t", Item={"pk": {"S": str(n)}}))
    assert max(most) == 1


def test_together_lets_one_thread_at_a_time_make_a_client(monkeypatch):
    """boto3's default session is not made for two threads that make clients at once."""
    inside, most = [], []
    real = boto3.session.Session.client

    def slow(self, *args, **kwargs):
        inside.append(1)
        most.append(len(inside))
        threading.Event().wait(0.02)
        inside.pop()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(boto3.session.Session, "client", slow)
    Kit(settle=0).together(4, lambda n: boto3.resource("sqs") if n % 2 else boto3.client("sqs"))
    assert max(most) == 1
    assert boto3.session.Session.client is slow


def test_an_error_an_answer_raises_is_of_the_class_the_client_catches():
    def refuse(request):
        raise ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "later"}}, "SendEmail")

    mail = {"FromEmailAddress": "a@b.example", "Content": {}}
    with Kit(settle=0) as kit:
        kit.answer("sesv2.SendEmail", refuse)
        ses = boto3.client("sesv2")
        with pytest.raises(ses.exceptions.TooManyRequestsException, match="later"):
            ses.send_email(**mail)
        kit.verify("sesv2.SendEmail")  # raised as it is: not tried again
