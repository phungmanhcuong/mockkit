"""0.5 review round 3 (Gemini Neon High): each test fails on the code before the fix."""

import threading
import time

import boto3
import pytest
import requests
from botocore.exceptions import ClientError

from mockkit import Kit, MockError

R = "ap-southeast-1"
Q = f"https://sqs.{R}.amazonaws.com/123456789012/audit"
SENT = {"MessageId": "m-1", "MD5OfMessageBody": "x"}
PAY = {"method": "POST", "path": "/v1/refunds", "status": 201, "json": {"id": "pr_9"}, "name": "pay"}


def ddb():
    return boto3.client("dynamodb", region_name=R)


def sqs():
    return boto3.client("sqs", region_name=R)


def later(seconds, fn):
    t = threading.Timer(seconds, fn)
    t.start()
    return t


def stop(t):
    t.cancel()
    t.join()


def until(check, seconds=5.0):
    """Wait until `check()` is true: a thread's first call can take a while on a slow machine (making its client)."""
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timed out waiting for the other thread"
        time.sleep(0.01)


# -- verify / in_order ------------------------------------------------------------------------------------------
def test_verify_by_stub_with_timeout_returns_once_the_stub_answered():
    with Kit() as kit:
        kit.load_doc({"http": [PAY]})
        t = later(0.2, lambda: requests.post(f"{kit.url}/v1/refunds", json={}, timeout=5))
        try:
            start = time.monotonic()
            kit.verify(stub="pay", timeout=3)
            assert time.monotonic() - start < 1.5
        finally:
            stop(t)


def test_in_order_does_not_let_one_call_fill_two_steps():
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
        sqs().send_message(QueueUrl=Q, MessageBody="{}")
        (call,) = kit.verify("sqs.SendMessage")
        with pytest.raises(MockError, match=r"#1 sqs.SendMessage .*is named twice"):
            kit.in_order("sqs.SendMessage", call)


def test_a_query_string_in_a_target_is_refused():
    with Kit() as kit, pytest.raises(MockError, match=r"use match=\{'query': \{\.\.\.\}\}"):
        kit.verify("GET /v1/items?status=ok", times=0)


def test_counts_without_a_target_are_refused_not_ignored():
    with Kit() as kit, pytest.raises(MockError, match="verify needs a target or stub="):
        kit.verify(times=0)


def test_a_remembered_value_set_while_verify_waits_is_used():
    rid = {"$regex": "^(?P<rid>r-[0-9]+)$"}
    doc = {
        "aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT, "match": {"MessageBody": rid}}],
        "http": [{**PAY, "match": {"json": {"id": "${rid}"}}}],
    }
    with Kit() as kit:
        kit.load_doc(doc)

        def flow():
            sqs().send_message(QueueUrl=Q, MessageBody="r-7")
            requests.post(f"{kit.url}/v1/refunds", json={"id": "r-7"}, timeout=5)

        t = later(0.2, flow)
        try:
            kit.verify("POST /v1/refunds", match={"json": {"id": "${rid}"}}, timeout=3)
        finally:
            stop(t)


def test_plain_with_a_stub_name_uses_the_stubs_operation():
    get = {"service": "dynamodb", "operation": "GetItem", "plain": True, "name": "order", "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [get]})
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        kit.verify(stub="order", match={"Key": {"pk": "1"}}, plain=True)
        with pytest.raises(MockError, match="plain= is for AWS"):
            kit.verify("POST /v1/refunds", plain=True, times=0)


def test_timeout_that_runs_out_fails_without_waiting_after():
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT, "lenient": True}]})
        start = time.monotonic()
        with pytest.raises(MockError, match="got 0"):
            kit.verify("sqs.SendMessage", timeout=0.2, after=2)
        assert time.monotonic() - start < 1


# -- answer, threads, end of test ----------------------------------------------------------------------------------
def test_an_answer_can_raise_an_aws_error_like_thenanswer_can_throw():
    def missing(r):
        raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "GetItem")

    with Kit() as kit:
        kit.answer("dynamodb.GetItem", missing)
        with pytest.raises(ClientError, match="ResourceNotFoundException"):
            ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_an_answer_error_in_another_thread_is_not_called_a_missing_stub():
    kit = Kit()
    kit.answer("dynamodb.GetItem", lambda r: r["missing"], plain=True)
    with pytest.raises(MockError) as err, kit:
        t = threading.Thread(target=lambda: ddb().get_item(TableName="t", Key={"pk": {"S": "1"}}))
        t.start()
        t.join()
    assert "answer dynamodb.GetItem raised KeyError: 'missing' (in thread" in str(err.value)
    assert "had no stub" not in str(err.value)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_end_check_waits_for_an_answer_still_running():
    def slow(r):
        time.sleep(0.3)
        raise ValueError("late")

    kit = Kit()
    kit.answer("sqs.SendMessage", slow)
    t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
    try:
        with pytest.raises(MockError, match="raised ValueError: late"), kit:
            t.start()
    finally:
        t.join()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_too_many_calls_in_another_thread_fails_the_test():
    kit = Kit()
    kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
    kit.aws.max_calls = 3

    def loop():
        for _ in range(5):
            sqs().send_message(QueueUrl=Q, MessageBody="{}")

    with pytest.raises(MockError, match="more than 3 AWS calls"), kit:
        t = threading.Thread(target=loop)
        t.start()
        t.join()


def test_a_failing_test_keeps_its_own_error_and_the_server_stops():
    kit = Kit()
    kit.load_doc({"http": [{**PAY, "lenient": True}]})
    with pytest.raises(ZeroDivisionError), kit:
        kit.http._errors.append(RuntimeError("handler broke"))
        raise ZeroDivisionError("the test's own error")
    assert kit.http._server is None


# -- matching -------------------------------------------------------------------------------------------------
def test_operators_inside_a_plain_dynamodb_map_still_work():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [{**put, "match": {"Item": {"meta": {"id": {"$regex": "^ord-"}}}}}]})
        ddb().put_item(TableName="t", Item={"meta": {"M": {"id": {"S": "ord-1"}}}})


def test_a_file_that_fails_to_load_leaves_no_stubs_behind(write):
    spec = write("spec.yaml", "openapi: 3.0.0\ninfo: {title: t, version: '1'}\npaths: {}\n")
    kit = Kit(settle=0)
    bad = {"openapi": str(spec), "aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]}
    bad["http"] = [{"method": "GET", "path": "/nowhere", "json": {}, "name": "n"}]
    with pytest.raises(MockError, match="contract"):
        kit.load_doc(bad)
    assert kit.aws.entries == [] and kit.http.entries == []
    kit.load_doc({"http": [{"method": "GET", "path": "/x", "name": "n", "lenient": True}]})


@pytest.mark.parametrize(
    "bad, says",
    [
        ({"SS": {"$unordered": [{"$exists": True}]}}, "has no key"),
        ({"S": {"$regex": "["}}, "is not a valid regular expression"),
        ({"S": {"$exists": "false"}}, "`\\$exists` takes true or false"),
    ],
)
def test_wrong_operators_fail_when_the_file_loads(bad, says):
    put = {"service": "dynamodb", "operation": "PutItem", "response": {}, "match": {"Item": {"x": bad}}}
    with pytest.raises(MockError, match=says):
        Kit().load_doc({"aws": [put]})


def test_plain_numbers_and_regexes_mean_a_number_set():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [{**put, "match": {"Item": {"n": {"$unordered": [1, {"$regex": "^2"}]}}}}]})
        ddb().put_item(TableName="t", Item={"n": {"NS": ["20", "1"]}})


def test_a_doubled_item_is_called_extra():
    put = {"service": "dynamodb", "operation": "PutItem", "response": {}}
    kit = Kit()
    kit.load_doc({"aws": [{**put, "match": {"Item": {"t": {"L": {"$unordered": [{"S": "a"}, {"S": "b"}]}}}}}]})
    with pytest.raises(MockError, match=r"extra request items \[\{'S': 'a'\}\]"), kit:
        ddb().put_item(TableName="t", Item={"t": {"L": [{"S": "a"}, {"S": "a"}, {"S": "b"}]}})


# -- the cause note -------------------------------------------------------------------------------------------
def why(stub, **request):
    kit = Kit(settle=0)
    kit.load_doc({"http": [stub]})
    with pytest.raises(MockError) as err, kit:
        requests.post(f"{kit.url}/v1/refunds", timeout=5, **request)
    return str(err.value)


def test_the_reason_names_the_part_that_really_differs():
    stub = {**PAY, "match": {"headers": {"Authorization": "Bearer ok"}, "body_contains": "hi"}}
    assert "match.body_contains: 'hi' is not in the body" in why(
        stub, data="bye", headers={"Authorization": "Bearer ok"}
    )
    stub = {**PAY, "match": {"json_exact": {"a": 1}, "sigv4_service": "es"}}
    text = why(stub, json={"a": 1})
    assert "json_exact" not in text and "match.sigv4_service: stub wants 'es'" in text


def test_the_reason_treats_remembered_numbers_as_the_match_does():
    rem = {"service": "sqs", "operation": "SendMessage", "response": SENT, "remember": {"n": "DelaySeconds"}}
    stub = {**PAY, "match": {"query": {"n": "${n}"}, "json": {"ok": True}}}
    kit = Kit(settle=0)
    kit.load_doc({"aws": [rem], "http": [stub]})
    with pytest.raises(MockError) as err, kit:
        sqs().send_message(QueueUrl=Q, MessageBody="{}", DelaySeconds=42)
        requests.post(f"{kit.url}/v1/refunds?n=42", json={"ok": False}, timeout=5)
    assert "match.json.ok: stub wants True, request has False" in str(err.value)


def test_a_setup_failure_gets_the_mockkit_note(pytester):
    pytester.makepyfile("""
        import pytest, requests

        @pytest.fixture
        def seeded(mockkit):
            stub = {"method": "POST", "path": "/seed", "match": {"json": {"n": 1}}, "name": "seed"}
            mockkit.load_doc({"http": [stub]})
            requests.post(f"{mockkit.url}/seed", json={"n": 2}, timeout=5).raise_for_status()

        def test_it(seeded):
            pass
    """)
    r = pytester.runpytest("-p", "no:cacheprovider")
    r.assert_outcomes(errors=1)
    r.stdout.fnmatch_lines(["*- mockkit -*", "*seed: match.json.n: stub wants 1, request has 2*"])


def test_numbers_follow_the_order_stubs_were_matched_in():
    """Concurrent requests: the call numbered first must be the one that took the times: 1 stub."""
    with Kit(settle=0) as kit:
        kit.load_doc({"http": [{**PAY, "times": 1, "lenient": True}]})
        threads = [
            threading.Thread(target=lambda: requests.post(f"{kit.url}/v1/refunds", json={}, timeout=5))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        kit.http.unmatched.clear()
    answered = [c.seq for c in kit.calls if c.stub == "pay"]
    assert answered == [1]


# == review round 4 ================================================================================================
def test_a_misspelt_remembered_name_fails_instead_of_passing_times_0():
    with Kit() as kit:
        kit.load_doc({"http": [{**PAY, "lenient": True}]})
        requests.post(f"{kit.url}/v1/refunds", json={"id": "1"}, timeout=5)
        with pytest.raises(MockError, match=r"match needs \$\{oder_id\}, which no call has set yet"):
            kit.verify("POST /v1/refunds", times=0, match={"json": {"id": "${oder_id}"}})


def test_the_hint_lists_only_calls_that_differ():
    with Kit() as kit:
        kit.load_doc({"http": [{**PAY, "lenient": True}]})
        requests.post(f"{kit.url}/v1/refunds", json={"amount": 100}, timeout=5)
        with pytest.raises(MockError) as err:
            kit.verify("POST /v1/refunds", times=0, match={"json": {"amount": 100}})
    assert "#1:" not in str(err.value)


def test_in_order_takes_one_call_per_list():
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
        sqs().send_message(QueueUrl=Q, MessageBody="{}")
        sqs().send_message(QueueUrl=Q, MessageBody="{}")
        calls = kit.verify("sqs.SendMessage", times=2)
        with pytest.raises(MockError, match=r"a list in in_order must hold one call; pass calls\[0\]"):
            kit.in_order(calls, "dynamodb.GetItem")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_strict_false_still_fails_a_missing_stub_in_another_thread():
    kit = Kit(strict=False)
    with pytest.raises(MockError, match="an AWS call had no stub"), kit:
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        t.join()


def test_an_answer_can_raise_a_botocore_error():
    from botocore.exceptions import ReadTimeoutError

    def slow(r):
        raise ReadTimeoutError(endpoint_url="https://sqs")

    with Kit() as kit:
        kit.answer("sqs.SendMessage", slow)
        with pytest.raises(ReadTimeoutError):
            sqs().send_message(QueueUrl=Q, MessageBody="{}")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_threads_are_told_apart_by_id_not_name():
    kit = Kit()
    with pytest.raises(MockError, match="an AWS call had no stub"), kit:
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"), name="MainThread")
        t.start()
        t.join()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_settle_0_still_waits_for_an_answer_that_is_running():
    def slow(r):
        time.sleep(0.3)
        raise ValueError("late")

    kit = Kit(settle=0)
    kit.answer("sqs.SendMessage", slow, lenient=True)
    t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
    try:
        with pytest.raises(MockError, match="raised ValueError: late"), kit:
            t.start()
            until(lambda: kit.aws.busy > 0)
    finally:
        t.join()


@pytest.mark.parametrize(
    "bad, says",
    [
        ({"Payload": {"$json": {"$exists": False}}}, "checks a key"),
        ({"$exists": False}, "checks a key"),
        ({"Key": {"S": {"$regex": b"^a"}}}, "`\\$regex` takes text"),
    ],
)
def test_more_wrong_operators_fail_when_the_file_loads(bad, says):
    with pytest.raises(MockError, match=says):
        Kit().load_doc({"aws": [{"service": "lambda", "operation": "Invoke", "response": {}, "match": bad}]})


def test_numbers_with_json_are_not_a_number_set():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [{**put, "match": {"Item": {"n": {"$unordered": [1, {"$json": {"k": 1}}]}}}}]})
        ddb().put_item(TableName="t", Item={"n": {"L": [{"S": '{"k": 1}'}, {"N": "1"}]}})


def test_a_bad_response_file_name_is_a_mock_error():
    with pytest.raises(MockError, match="`response_file` must be a path"):
        Kit().load_doc({"aws": [{"service": "s3", "operation": "GetObject", "response_file": 123}]})


def test_an_entry_that_fails_a_check_is_left_unchanged(write):
    write("r.json", {"Body": "x"})
    stub = {"service": "s3", "operation": "GetObject", "response_file": "r.json", "lenient": "yes"}
    kit = Kit(base=write("r.json", {"Body": "x"}).parent)
    with pytest.raises(MockError, match="lenient"):
        kit.load_doc({"aws": [stub]})
    assert "response" not in stub


# == review round 5 ================================================================================================
def test_timeout_is_refused_when_the_count_can_be_zero():
    with Kit() as kit, pytest.raises(MockError, match="timeout= has nothing to wait for"):
        kit.verify("sqs.SendMessage", times=0, timeout=2, after=0.1)


@pytest.mark.parametrize("kw", [{"at_least": -1}, {"times": -1}, {"after": -0.5}, {"timeout": -1}, {"times": True}])
def test_negative_or_odd_counts_and_times_are_refused(kw):
    with Kit() as kit, pytest.raises(MockError, match="must be"):
        kit.verify("sqs.SendMessage", **kw)


def test_no_wait_is_reported_when_verify_did_not_wait():
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
        sqs().send_message(QueueUrl=Q, MessageBody="{}")
        sqs().send_message(QueueUrl=Q, MessageBody="{}")
        start = time.monotonic()
        with pytest.raises(MockError) as err:
            kit.verify("sqs.SendMessage", timeout=5)
    assert time.monotonic() - start < 1 and "waited" not in str(err.value)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_note_says_why_an_aws_stub_did_not_match_in_another_thread():
    kit = Kit(settle=0)
    kit.load_doc(
        {
            "aws": [
                {
                    "service": "sqs",
                    "operation": "SendMessage",
                    "response": SENT,
                    "lenient": True,
                    "match": {"QueueUrl": Q},
                }
            ]
        }
    )
    with kit:
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q + "-other", MessageBody="{}"))
        t.start()
        t.join()
        note = kit.causes()
        kit.aws.errors.clear()
    assert "sqs.SendMessage had no stub (in thread" in note and "match.QueueUrl" in note


@pytest.mark.parametrize(
    "item, sent",
    [
        ({"$unordered": ["b", "a"]}, {"L": [{"S": "a"}, {"S": "b"}]}),
        ({"$unordered": ["b", "a"]}, {"SS": ["a", "b"]}),
        ({"$unordered": [2, 1]}, {"L": [{"N": "1"}, {"N": "2"}]}),
        ({"$unordered": [{"$regex": "^1"}, {"$regex": "^2"}]}, {"NS": ["20", "10"]}),
    ],
)
def test_plain_unordered_matches_a_set_or_a_list(item, sent):
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [{**put, "match": {"Item": {"t": item}}}]})
        ddb().put_item(TableName="t", Item={"t": sent})


def test_an_operator_with_extra_keys_fails_when_the_file_loads():
    get = {"service": "dynamodb", "operation": "GetItem", "response": {}}
    with pytest.raises(MockError, match=r"`\$regex` stands alone"):
        Kit().load_doc({"aws": [{**get, "match": {"Key": {"pk": {"S": {"$regex": "^o-", "$exists": True}}}}}]})


# == review round 6 ================================================================================================
def slow_lookup(monkeypatch, seconds=0.3):
    """Widen the gap between a call being logged and its stub being found, as a busy machine would."""
    from mockkit.aws import AwsMock

    real = AwsMock._find

    def slow(self, *a, **kw):
        time.sleep(seconds)
        return real(self, *a, **kw)

    monkeypatch.setattr(AwsMock, "_find", slow)


def test_verify_returns_calls_only_once_their_stub_is_known(monkeypatch):
    slow_lookup(monkeypatch)
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT, "name": "audit"}]})
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        try:
            (call,) = kit.verify("sqs.SendMessage", timeout=3)
            assert call.stub == "audit"
            kit.verify(stub="audit")
        finally:
            t.join()


def test_the_end_wait_wakes_when_a_stub_is_used_not_only_on_new_calls(monkeypatch):
    slow_lookup(monkeypatch)
    kit = Kit(settle=3)
    kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
    t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
    start = time.monotonic()
    try:
        with kit:
            t.start()
    finally:
        t.join()
    assert time.monotonic() - start < 2


def test_a_target_and_a_stub_that_cannot_meet_are_refused():
    with Kit() as kit:
        kit.load_doc({"http": [{**PAY, "lenient": True}]})
        with pytest.raises(MockError, match=r"stub 'pay' answers POST /v1/refunds, not dynamodb.PutItem"):
            kit.verify("dynamodb.PutItem", stub="pay", times=0)
        with pytest.raises(MockError, match="answers POST"):
            kit.verify("GET /v1/refunds", stub="pay", times=0)


@pytest.mark.parametrize("target, says", [("PSOT /v1/refunds", "unknown HTTP method"), ("POST /v1/x#y", "no #")])
def test_odd_http_targets_are_refused(target, says):
    with Kit() as kit, pytest.raises(MockError, match=says):
        kit.verify(target, times=0)


def test_no_hint_when_there_are_too_many_calls():
    put = {"service": "dynamodb", "operation": "PutItem", "response": {}, "lenient": True}
    with Kit() as kit:
        kit.load_doc({"aws": [put]})
        ddb().put_item(TableName="t", Item={"id": {"S": "a"}})
        ddb().put_item(TableName="t", Item={"id": {"S": "b"}})
        with pytest.raises(MockError) as err:
            kit.verify("dynamodb.PutItem", match={"Item": {"id": {"S": "a"}}}, times=0)
    assert "#2:" not in str(err.value)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_pytest_fail_inside_an_answer_in_another_thread_fails_the_test():
    kit = Kit()
    kit.answer("sqs.SendMessage", lambda r: pytest.fail("wrong queue"), lenient=True)
    with pytest.raises(MockError, match="raised Failed: wrong queue"), kit:
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        t.join()


def test_the_internal_either_key_is_refused_in_a_stub():
    get = {"service": "dynamodb", "operation": "GetItem", "response": {}}
    with pytest.raises(MockError, match=r"`\$either` is not a match operator"):
        Kit().load_doc({"aws": [{**get, "match": {"Key": {"pk": {"$either": 1}}}}]})


def test_plain_numbers_and_regexes_match_a_list_of_numbers():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [{**put, "match": {"Item": {"n": {"$unordered": [1, {"$regex": "^2"}]}}}}]})
        ddb().put_item(TableName="t", Item={"n": {"L": [{"N": "20"}, {"N": "1"}]}})


def test_a_plain_unordered_mismatch_names_every_type_it_accepts():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    kit = Kit()
    kit.load_doc({"aws": [{**put, "match": {"Item": {"t": {"$unordered": ["a", "b"]}}}}]})
    with pytest.raises(MockError, match=r"match.Item.t: stub wants one of SS, L; request has \{'S': 'a'\}"), kit:
        ddb().put_item(TableName="t", Item={"t": {"S": "a"}})


# == review round 7 ================================================================================================
def test_in_order_waits_for_a_call_still_being_answered_then_counts_it(monkeypatch):  # R7, changed in R9
    slow_lookup(monkeypatch)
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        try:
            until(lambda: kit.calls)  # logged, but its stub is not found yet
            with pytest.raises(MockError, match="dynamodb.GetItem was never called"):
                kit.in_order("sqs.SendMessage", "dynamodb.GetItem")
        finally:
            t.join()


def test_a_match_with_bytes_does_not_crash():
    with Kit() as kit:
        kit.verify("s3.PutObject", match={"Body": b"x"}, times=0)


@pytest.mark.parametrize("kw", [{"after": float("nan")}, {"timeout": float("inf")}])
def test_nan_and_infinity_are_refused(kw):
    with Kit() as kit, pytest.raises(MockError, match="must be"):
        kit.verify("sqs.SendMessage", **kw)


def test_in_order_with_no_calls_says_none():
    with Kit() as kit, pytest.raises(MockError, match="calls: none"):
        kit.in_order("sqs.SendMessage", "dynamodb.GetItem")


def test_a_plain_unordered_mismatch_compares_with_the_closest_list():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    kit = Kit()
    rx = {"$unordered": [{"$regex": "^prod-"}, {"$regex": "^us-"}]}
    kit.load_doc({"aws": [{**put, "match": {"Item": {"t": rx}}}]})
    with pytest.raises(MockError) as err, kit:
        ddb().put_item(TableName="t", Item={"t": {"L": [{"S": "prod-1"}, {"S": "eu-1"}]}})
    text = str(err.value)
    assert "no request item for [{'$regex': '^us-'}]" in text and "'N'" not in text and "$either" not in text


# == review round 8 ================================================================================================
def test_a_failure_marks_calls_still_in_flight(monkeypatch):
    slow_lookup(monkeypatch)
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        try:
            until(lambda: kit.calls)
            with pytest.raises(MockError, match=r"#1 sqs.SendMessage \(in flight\)"):
                kit.verify("sqs.SendMessage", at_least=2)  # no upper limit: it does not wait for the call
        finally:
            t.join()


def test_in_order_needs_two_steps_and_says_so_for_an_empty_list():
    with Kit() as kit:
        with pytest.raises(MockError, match="in_order needs at least 2 steps"):
            kit.in_order("sqs.SendMessage")
        with pytest.raises(MockError, match="an empty list") as err:
            kit.in_order([], "sqs.SendMessage")
    assert "calls[0]" not in str(err.value)


def test_no_empty_did_you_mean():
    with Kit() as kit, pytest.raises(MockError) as err:
        kit.verify("dynamodb.Zzz", times=0)
    assert "did you mean" not in str(err.value)


def test_an_answer_error_the_code_catches_in_the_test_thread_still_fails():
    kit = Kit()
    kit.answer("sqs.SendMessage", lambda r: r["missing"], plain=True)
    with pytest.raises(MockError, match="answer sqs.SendMessage raised KeyError"), kit:
        try:
            sqs().send_message(QueueUrl=Q, MessageBody="{}")
        except Exception:
            pass  # Lambda code often catches every error


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_call_still_answered_after_the_wait_fails_the_test():
    kit = Kit(settle=0)
    kit.answer("sqs.SendMessage", lambda r: time.sleep(2) or {"MessageId": "m"}, lenient=True)
    t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
    try:
        with pytest.raises(MockError, match="still being answered"), kit:
            t.start()
            until(lambda: kit.aws.busy > 0)
    finally:
        t.join()


def test_the_note_waits_for_an_answer_that_is_still_running(pytester):
    pytester.makepyfile("""
        import threading, time, boto3

        Q = "https://sqs.ap-southeast-1.amazonaws.com/123456789012/audit"

        def slow(r):
            time.sleep(0.3)
            raise RuntimeError("late")

        def test_it(mockkit):
            mockkit.answer("sqs.SendMessage", slow, lenient=True)
            sqs = boto3.client("sqs", region_name="ap-southeast-1")
            threading.Thread(target=lambda: sqs.send_message(QueueUrl=Q, MessageBody="{}")).start()
            end = time.monotonic() + 5
            while not mockkit.aws.busy and time.monotonic() < end:  # the call has started
                time.sleep(0.01)
            assert False, "the test fails first"
    """)
    r = pytester.runpytest("-p", "no:cacheprovider", "-W", "ignore::pytest.PytestUnhandledThreadExceptionWarning")
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*- mockkit -*", "*answer sqs.SendMessage raised RuntimeError: late*"])


def test_plain_unordered_regex_matches_a_list_of_numbers_and_text():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [{**put, "match": {"Item": {"v": {"$unordered": [{"$regex": "^\\d+$"}, "ok"]}}}}]})
        ddb().put_item(TableName="t", Item={"v": {"L": [{"N": "10"}, {"S": "ok"}]}})


# == review round 9 ================================================================================================
def test_never_counts_a_call_still_being_answered(monkeypatch):
    slow_lookup(monkeypatch, 0.4)
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT, "lenient": True}]})
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        try:
            until(lambda: kit.calls)
            with pytest.raises(MockError, match="wanted no call, got 1"):
                kit.verify("sqs.SendMessage", times=0, after=0.1)
        finally:
            t.join()


def test_in_order_waits_for_a_call_still_being_answered(monkeypatch):
    with Kit() as kit:
        kit.load_doc(
            {
                "aws": [
                    GET_STUB := {"service": "dynamodb", "operation": "GetItem", "response": {}},
                    {"service": "sqs", "operation": "SendMessage", "response": SENT},
                ]
            }
        )
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        slow_lookup(monkeypatch)
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        try:
            until(lambda: len(kit.calls) == 2)
            kit.in_order("dynamodb.GetItem", "sqs.SendMessage")
        finally:
            t.join()
    assert GET_STUB


def test_a_match_that_is_not_an_object_is_refused():
    with Kit() as kit, pytest.raises(MockError, match="match must be an object"):
        kit.verify("POST /v1/refunds", match="json", times=0)


def test_the_note_shows_an_answer_error_the_code_caught_in_the_test_thread():
    kit = Kit(settle=0)
    kit.answer("sqs.SendMessage", lambda r: r["Typo"], plain=True)
    with kit:
        try:
            sqs().send_message(QueueUrl=Q, MessageBody="{}")
        except Exception:
            pass
        note = kit.causes()
        kit.aws.errors.clear()
    assert "answer sqs.SendMessage raised KeyError: 'Typo'" in note


def test_a_plain_regex_mismatch_does_not_ask_for_numbers():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    kit = Kit()
    kit.load_doc({"aws": [{**put, "match": {"Item": {"t": {"$unordered": [{"$regex": "^prod-"}]}}}}]})
    with pytest.raises(MockError) as err, kit:
        ddb().put_item(TableName="t", Item={"t": {"L": [{"S": "dev-1"}]}})
    assert "'N'" not in str(err.value)


# == review round 10 ===============================================================================================
def test_never_by_stub_name_waits_for_a_call_still_being_answered(monkeypatch):
    slow_lookup(monkeypatch, 0.4)
    with Kit() as kit:
        kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT, "name": "audit"}]})
        t = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        t.start()
        try:
            until(lambda: kit.calls)
            with pytest.raises(MockError, match="wanted no call, got 1"):
                kit.verify(stub="audit", times=0)
        finally:
            t.join()


def test_a_non_object_match_is_refused_before_names_are_read():
    with Kit() as kit, pytest.raises(MockError, match="match must be an object"):
        kit.verify("POST /v1/refunds", match="${order_id}", times=0)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_stuck_call_does_not_hide_another_threads_error():
    kit = Kit(settle=0)
    kit.answer("dynamodb.GetItem", lambda r: time.sleep(2) or {}, lenient=True)
    stuck = threading.Thread(target=lambda: ddb().get_item(TableName="t", Key={"pk": {"S": "1"}}))
    lost = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
    try:
        with pytest.raises(MockError) as err, kit:
            stuck.start()
            lost.start()
            lost.join()
    finally:
        stuck.join()
    assert "still being answered" in str(err.value) and "an AWS call had no stub" in str(err.value)


def test_the_note_shows_http_handler_errors():
    with Kit(settle=0) as kit:
        kit.http._errors.append(RuntimeError("template broke"))
        note = kit.causes()
        kit.http._errors.clear()
    assert "HTTP stub handler failed: RuntimeError('template broke')" in note


def test_a_plain_regex_matches_a_number_on_its_own_too():
    put = {"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}
    with Kit() as kit:
        kit.load_doc({"aws": [{**put, "match": {"Item": {"n": {"$regex": "^10$"}}}}]})
        ddb().put_item(TableName="t", Item={"n": {"N": "10"}})
