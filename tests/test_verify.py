"""0.5: ideas from Mockito. Lists in any order, lenient stubs, stub names (more sections follow per milestone)."""

import boto3
import pytest
import requests

from mockkit import Kit, MockError

R = "ap-southeast-1"


def ddb():
    return boto3.client("dynamodb", region_name=R)


def put(**item):
    return {"service": "dynamodb", "operation": "PutItem", "response": {}, "match": {"Item": item}}


# -- $unordered ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("sent", [["refund", "customer-initiated"], ["customer-initiated", "refund"]])
def test_a_string_set_matches_in_any_order(sent):
    with Kit() as kit:
        kit.load_doc({"aws": [put(tags={"SS": {"$unordered": ["customer-initiated", "refund"]}})]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": sent}})


@pytest.mark.parametrize("sent", [["refund"], ["refund", "customer-initiated", "vip"], ["refund", "refund"]])
def test_a_missing_extra_or_doubled_item_does_not_match(sent):
    kit = Kit()
    kit.load_doc({"aws": [put(tags={"SS": {"$unordered": ["customer-initiated", "refund"]}})]})
    with pytest.raises(MockError, match=r"\$unordered"), kit:
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": sent}})


def test_plain_unordered_strings_mean_a_string_set():
    with Kit() as kit:
        kit.load_doc({"aws": [{**put(tags={"$unordered": ["b", "a"]}), "plain": True}]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": ["a", "b"]}})


def test_plain_unordered_numbers_mean_a_number_set():
    with Kit() as kit:
        kit.load_doc({"aws": [{**put(sizes={"$unordered": [2, 10]}), "plain": True}]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "sizes": {"NS": ["10", "2"]}})


def test_plain_unordered_strings_do_not_match_a_list():
    """A list (L) keeps its order in DynamoDB; writing one where a set was meant is a bug to catch."""
    kit = Kit()
    kit.load_doc({"aws": [{**put(tags={"$unordered": ["b", "a"]}), "plain": True}]})
    with pytest.raises(MockError), kit:
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"L": [{"S": "a"}, {"S": "b"}]}})


def test_unordered_items_can_be_matchers_and_are_paired_one_to_one():
    """A greedy pairing would give "r-abc" to the regex and then fail; the right pairing exists."""
    with Kit() as kit:
        kit.load_doc({"aws": [put(ids={"SS": {"$unordered": [{"$regex": "^r-"}, "r-abc"]}})]})
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "ids": {"SS": ["r-abc", "r-def"]}})


def test_unordered_works_for_http_json_bodies():
    stub = {"method": "POST", "path": "/v1/tags", "match": {"json": {"tags": {"$unordered": [1, 2, 3]}}}}
    with Kit() as kit:
        kit.load_doc({"http": [stub]})
        assert requests.post(f"{kit.url}/v1/tags", json={"tags": [3, 1, 2]}, timeout=5).status_code == 200


def test_the_mismatch_names_the_items_that_found_no_partner():
    kit = Kit()
    kit.load_doc({"aws": [put(tags={"SS": {"$unordered": ["customer-initiated", "refund"]}})]})
    with pytest.raises(MockError) as err, kit:
        ddb().put_item(TableName="t", Item={"pk": {"S": "1"}, "tags": {"SS": ["refund", "vip"]}})
    assert "match.Item.tags.SS: $unordered" in str(err.value)
    assert "'customer-initiated'" in str(err.value) and "'vip'" in str(err.value)


@pytest.mark.parametrize(
    "bad, says",
    [
        ({"$unordered": "a"}, r"`\$unordered` takes a list"),
        ({"SS": {"$unordered": [{"$regex": "^(?P<rid>r-.*)$"}]}}, "named group"),
    ],
)
def test_a_wrong_unordered_fails_when_the_file_loads(bad, says):
    with pytest.raises(MockError, match=says):
        Kit().load_doc({"aws": [put(tags=bad)]})


# -- lenient --------------------------------------------------------------------------------------------------
GET = {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": {"pk": "1"}}}


def test_an_unused_lenient_stub_does_not_fail_the_test():
    with Kit() as kit:
        kit.load_doc({"aws": [{**GET, "lenient": True}]})


def test_an_unused_normal_stub_still_fails_next_to_a_lenient_one():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "lenient": True}, put(pk={"S": "1"})]})
    with pytest.raises(MockError, match=r"unused stub inline#aws\[1\]"):
        with kit:
            pass


def test_lenient_does_not_lift_times():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "lenient": True, "times": 1}]})
    with kit:
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        with pytest.raises(MockError, match="used up"):
            ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})


def test_lenient_must_be_true_or_false():
    with pytest.raises(MockError, match="`lenient` must be true or false"):
        Kit().load_doc({"aws": [{**GET, "lenient": "yes"}]})


# -- names ----------------------------------------------------------------------------------------------------
def test_a_stub_name_appears_in_messages():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "name": "order o-1"}]})
    with pytest.raises(MockError, match=r"unused stub inline#aws\[0\] \(order o-1\)"):
        with kit:
            pass


def test_two_stubs_with_one_name_fail_when_loaded_even_across_aws_and_http():
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "name": "pay"}]})
    with pytest.raises(MockError, match="two stubs are named 'pay'"):
        kit.load_doc({"http": [{"method": "POST", "path": "/pay", "name": "pay"}]})


def test_a_name_must_be_a_non_empty_string():
    with pytest.raises(MockError, match="`name` must be a non-empty string"):
        Kit().load_doc({"aws": [{**GET, "name": ""}]})


# -- one call list, verify, in_order --------------------------------------------------------------------------------
import threading  # noqa: E402
import time  # noqa: E402

SENT = {"MessageId": "m-1", "MD5OfMessageBody": "x"}
Q = f"https://sqs.{R}.amazonaws.com/123456789012/audit"


def refund_stubs():
    return {
        "aws": [
            {**GET, "name": "order", "lenient": True},
            {"service": "sqs", "operation": "SendMessage", "response": SENT, "lenient": True},
        ],
        "http": [
            {
                "method": "POST",
                "path": "/v1/refunds",
                "status": 201,
                "json": {"id": "pr_9"},
                "name": "pay",
                "lenient": True,
            }
        ],
    }


def sqs():
    return boto3.client("sqs", region_name=R)


def pay(kit, key="r-1", amount=3000):
    return requests.post(f"{kit.url}/v1/refunds", json={"amount": amount}, headers={"Idempotency-Key": key}, timeout=5)


def test_aws_and_http_calls_share_one_numbered_list():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        pay(kit)
        sqs().send_message(QueueUrl=Q, MessageBody="{}")
    assert [(c.seq, c.target) for c in kit.calls] == [
        (1, "dynamodb.GetItem"),
        (2, "POST /v1/refunds"),
        (3, "sqs.SendMessage"),
    ]
    assert [c.stub for c in kit.calls] == ["order", "pay", "inline#aws[1]"]
    assert kit.calls[1].request["headers"]["idempotency-key"] == "r-1"


def test_verify_means_exactly_once_like_mockito():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        pay(kit)
        assert [c.seq for c in kit.verify("POST /v1/refunds")] == [1]
        pay(kit)
        with pytest.raises(MockError) as err:
            kit.verify("POST /v1/refunds")
    msg = str(err.value)
    assert "POST /v1/refunds: wanted exactly 1 call, got 2 (#1, #2)" in msg
    assert "calls: #1 POST /v1/refunds (pay), #2 POST /v1/refunds (pay)" in msg


def test_verify_counts_never_at_least_and_at_most():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        kit.verify("POST /v1/refunds", times=0)
        pay(kit)
        pay(kit)
        kit.verify("POST /v1/refunds", at_least=2)
        kit.verify("POST /v1/refunds", at_most=2)
        with pytest.raises(MockError, match="wanted at most 1 call, got 2"):
            kit.verify("POST /v1/refunds", at_most=1)
        with pytest.raises(MockError, match="wanted no call, got 2"):
            kit.verify("POST /v1/refunds", times=0)
        with pytest.raises(MockError, match="give one of times, at_least, at_most"):
            kit.verify("POST /v1/refunds", times=1, at_least=1)


def test_verify_match_uses_the_stub_match_language():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        pay(kit, key="r-1", amount=3000)
        pay(kit, key="r-2", amount=500)
        (call,) = kit.verify("POST /v1/refunds", match={"headers": {"Idempotency-Key": "r-2"}, "json": {"amount": 500}})
        assert call.seq == 2
        with pytest.raises(MockError) as err:
            kit.verify("POST /v1/refunds", match={"json": {"amount": 999}})
    assert "matching" in str(err.value) and "got 0" in str(err.value)
    assert "#1: match.json.amount: stub wants 999, request has 3000" in str(err.value)


def test_verify_match_on_aws_typed_and_plain():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        kit.verify("dynamodb.GetItem", match={"Key": {"pk": {"S": "1"}}})
        kit.verify("dynamodb.GetItem", match={"Key": {"pk": "1"}}, plain=True)


def test_verify_match_reads_remembered_values_and_says_when_one_is_missing():
    rid = {"Idempotency-Key": {"$regex": "^(?P<rid>r-.+)$"}}
    doc = {"http": [{"method": "POST", "path": "/v1/refunds", "match": {"headers": rid}}]}
    with Kit() as kit:
        kit.load_doc(doc)
        with pytest.raises(MockError, match=r"needs \$\{rid\}, which no call has set yet"):
            kit.verify("POST /v1/refunds", match={"headers": {"Idempotency-Key": "${rid}"}})
        pay(kit, key="r-7")
        kit.verify("POST /v1/refunds", match={"headers": {"Idempotency-Key": "${rid}"}})


def test_verify_by_stub_name():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        pay(kit)
        kit.verify(stub="pay")
        kit.verify(stub="order", times=0)
        with pytest.raises(MockError, match="no stub is named 'pya'; names: order, pay"):
            kit.verify(stub="pya")


@pytest.mark.parametrize(
    "target, says",
    [
        ("dynamodb.PutItm", "did you mean"),
        ("dynamo.PutItem", "unknown AWS service"),
        ("POST", "a target is 'service.Operation' or 'METHOD /path'"),
        ("POST v1/refunds", "a path starts with /"),
    ],
)
def test_a_wrong_target_fails_at_once_so_times_0_cannot_pass_by_mistake(target, says):
    with Kit() as kit, pytest.raises(MockError, match=says):
        kit.verify(target, times=0)


def test_http_targets_ignore_method_case_and_accept_path_placeholders():
    with Kit() as kit:
        kit.load_doc({"http": [{"method": "GET", "path": "/v1/refunds/{rid}", "json": {}}]})
        requests.get(f"{kit.url}/v1/refunds/r-1?x=1", timeout=5)
        kit.verify("get /v1/refunds/{id}")
        kit.verify("GET /v1/refunds/r-1")


def test_timeout_waits_for_a_call_from_another_thread():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        late = threading.Timer(0.3, lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        late.start()
        try:
            start = time.monotonic()
            kit.verify("sqs.SendMessage", timeout=3)
            assert time.monotonic() - start < 2
        finally:
            late.join()  # never let a thread outlive the mocks: its call would go to real AWS


def test_timeout_fails_with_the_count_when_the_call_never_comes():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        with pytest.raises(MockError, match=r"sqs.SendMessage: wanted exactly 1 call, got 0 \(waited 0.2 s\)"):
            kit.verify("sqs.SendMessage", timeout=0.2)


def test_timeout_cannot_prove_never_or_at_most_use_after():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        with pytest.raises(MockError, match="use after="):
            kit.verify("sqs.SendMessage", times=0, timeout=1)


def test_after_waits_the_whole_time_and_catches_a_late_second_call():
    with Kit() as kit:
        kit.load_doc(refund_stubs())

        def twice():
            sqs().send_message(QueueUrl=Q, MessageBody="{}")
            time.sleep(0.2)
            sqs().send_message(QueueUrl=Q, MessageBody="{}")

        worker = threading.Thread(target=twice)
        worker.start()
        try:
            kit.verify("sqs.SendMessage", timeout=2)  # passes as soon as the first call is there
            with pytest.raises(MockError, match="wanted exactly 1 call, got 2"):
                kit.verify("sqs.SendMessage", after=0.5)
        finally:
            worker.join()


def test_in_order_across_aws_and_http():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        pay(kit)
        kit.in_order("dynamodb.GetItem", "POST /v1/refunds")
        with pytest.raises(MockError) as err:
            kit.in_order("POST /v1/refunds", "dynamodb.GetItem")
    assert "not in order: POST /v1/refunds (#2) came after dynamodb.GetItem (#1)" in str(err.value)


def test_in_order_does_not_pick_the_convenient_one_of_two_calls():
    """POST, GET, POST: in_order(GET, POST) must not pass by pairing GET with the second POST."""
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        pay(kit)
        ddb().get_item(TableName="t", Key={"pk": {"S": "1"}})
        pay(kit)
        with pytest.raises(MockError, match=r"POST /v1/refunds was called 2 times \(#1, #3\); pass the call you mean"):
            kit.in_order("dynamodb.GetItem", "POST /v1/refunds")
        first, second = kit.verify("POST /v1/refunds", times=2)
        kit.in_order("dynamodb.GetItem", second)
        with pytest.raises(MockError, match="not in order"):
            kit.in_order("dynamodb.GetItem", first)


def test_in_order_says_which_call_never_happened():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        pay(kit)
        with pytest.raises(MockError, match="dynamodb.GetItem was never called"):
            kit.in_order("dynamodb.GetItem", "POST /v1/refunds")


def test_calls_from_many_threads_get_unique_numbers():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        threads = [threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}")) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        kit.verify("sqs.SendMessage", times=20)
    assert sorted(c.seq for c in kit.calls) == list(range(1, 21))


# -- background threads -------------------------------------------------------------------------------------------
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_missing_stub_in_another_thread_fails_the_test():
    """0.4.0: the thread died with MockError, pytest only warned, and the test passed."""
    kit = Kit()
    kit.load_doc({"aws": [{**GET, "lenient": True}]})
    with pytest.raises(MockError) as err, kit:
        worker = threading.Thread(target=lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"), name="audit")
        worker.start()
        worker.join()
    assert "an AWS call had no stub (in thread audit)" in str(err.value)
    assert "no stub for sqs.SendMessage" in str(err.value)


def test_a_missing_stub_in_the_test_thread_is_left_to_the_test():
    """The test's own thread sees the error (old tests catch it with pytest.raises on purpose)."""
    with Kit():
        with pytest.raises(MockError, match="no stub for sqs.SendMessage"):
            sqs().send_message(QueueUrl=Q, MessageBody="{}")


def test_the_end_check_waits_for_a_late_call_from_another_thread():
    kit = Kit()
    kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
    late = threading.Timer(0.3, lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
    try:
        with kit:
            late.start()
    finally:
        late.cancel()  # if the wait did not happen, the call must not run after the mocks are gone
        late.join()
    assert [c.target for c in kit.calls] == ["sqs.SendMessage"]


def test_a_test_whose_stubs_are_all_used_does_not_wait():
    kit = Kit()
    kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
    start = time.monotonic()
    with kit:
        sqs().send_message(QueueUrl=Q, MessageBody="{}")
    assert time.monotonic() - start < 0.5


def test_a_stub_that_is_never_used_fails_after_the_wait():
    kit = Kit(settle=0.2)
    kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
    start = time.monotonic()
    with pytest.raises(MockError, match="unused stub"), kit:
        pass
    assert 0.2 <= time.monotonic() - start < 1


def test_settle_0_does_not_wait():
    kit = Kit(settle=0)
    kit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
    start = time.monotonic()
    with pytest.raises(MockError, match="unused stub"), kit:
        pass
    assert time.monotonic() - start < 0.2


def test_the_plugin_fails_a_thread_without_a_stub_and_reads_mockkit_settle(pytester):
    pytester.makeini("[pytest]\nmockkit_settle = 0.1\n")
    pytester.makepyfile("""
        import threading, time, boto3, pytest

        R = "ap-southeast-1"
        Q = f"https://sqs.{R}.amazonaws.com/123456789012/audit"
        SENT = {"MessageId": "m-1", "MD5OfMessageBody": "x"}

        TIMERS = []

        @pytest.fixture(autouse=True)
        def _cancel_timers():  # set up before mockkit, so it ends after it: no call outlives the mocks
            yield
            for t in TIMERS:
                t.cancel()
                t.join()

        def send():
            boto3.client("sqs", region_name=R).send_message(QueueUrl=Q, MessageBody="{}")

        def later(seconds):
            t = threading.Timer(seconds, send)
            TIMERS.append(t)
            t.start()

        def test_thread_without_stub(mockkit):
            t = threading.Thread(target=send)
            t.start()
            t.join()

        def test_late_call_within_settle(mockkit):
            mockkit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
            later(0.05)

        def test_late_call_after_settle(mockkit):
            mockkit.load_doc({"aws": [{"service": "sqs", "operation": "SendMessage", "response": SENT}]})
            later(0.6)
    """)
    r = pytester.runpytest("-p", "no:cacheprovider", "-W", "ignore::pytest.PytestUnhandledThreadExceptionWarning")
    r.assert_outcomes(passed=3, errors=2)  # a teardown error is counted next to the passed call
    r.stdout.fnmatch_lines(["*an AWS call had no stub (in thread Thread-*", "*unused stub inline#aws[[]0[]]*"])


# -- the real cause under the error ---------------------------------------------------------------------------------
CAUSE = """
    import threading, boto3, pytest, requests

    R = "ap-southeast-1"
    Q = f"https://sqs.{R}.amazonaws.com/123456789012/audit"
    PAY = {"method": "POST", "path": "/v1/refunds", "name": "pay", "times": 1, "json": {"id": "pr_9"},
           "match": {"headers": {"Idempotency-Key": "r-1"}}}

    def post(kit, key):
        r = requests.post(f"{kit.url}/v1/refunds", json={}, headers={"Idempotency-Key": key}, timeout=5)
        r.raise_for_status()
        return r.json()["id"]

    def test_wrong_header(mockkit):
        mockkit.load_doc({"http": [PAY]})
        post(mockkit, "r-2")

    def test_paid_twice(mockkit):
        mockkit.load_doc({"http": [PAY]})
        post(mockkit, "r-1")
        post(mockkit, "r-1")

    def test_needs_a_value(mockkit):
        stub = {**PAY, "match": {"headers": {"Idempotency-Key": "${rid}"}}}
        mockkit.load_doc({"http": [stub], "aws": [{"service": "sqs", "operation": "SendMessage", "lenient": True,
            "match": {"MessageBody": {"$regex": "(?P<rid>r-[0-9]+)"}}, "response": {"MessageId": "m"}}]})
        post(mockkit, "r-1")

    def test_thread_error_behind_a_failure(mockkit):
        sqs = boto3.client("sqs", region_name=R)
        t = threading.Thread(target=lambda: sqs.send_message(QueueUrl=Q, MessageBody="x"))
        t.start()
        t.join()
        assert False, "the code under test noticed nothing"
"""


def test_a_failed_test_shows_the_real_cause_even_with_show_capture_no(pytester):
    pytester.makepyfile(CAUSE)
    r = pytester.runpytest(
        "-p", "no:cacheprovider", "--show-capture=no", "-W", "ignore::pytest.PytestUnhandledThreadExceptionWarning"
    )
    r.assert_outcomes(failed=4)
    r.stdout.fnmatch_lines(
        [
            "*- mockkit -*",
            "*POST /v1/refunds (#1): no stub answered*",
            "*  pay: match.headers.idempotency-key: stub wants 'r-1', request has 'r-2'*",
            "*POST /v1/refunds (#2): no stub answered*",
            "*  pay: used up (times=1)*",
            "*  pay: needs ${rid}, which no call has set yet*",
            "*sqs.SendMessage had no stub (in thread Thread-*",
        ]
    )


def test_a_passing_test_with_an_unanswered_http_call_says_why(write):
    kit = Kit()
    kit.load_doc({"http": [{"method": "POST", "path": "/v1/refunds", "name": "pay", "match": {"json": {"amount": 1}}}]})
    with pytest.raises(MockError) as err, kit:
        requests.post(f"{kit.url}/v1/refunds", json={"amount": 2}, timeout=5)
        requests.post(f"{kit.url}/v1/refunds", json={"amount": 1}, timeout=5)
    assert "pay: match.json.amount: stub wants 1, request has 2" in str(err.value)


def test_the_story_section_shows_with_show_capture_no(pytester):
    pytester.makepyfile("""
        def test_story(story):
            story.given("nothing")
            with story.then("it fails"):
                assert 1 == 2
    """)
    r = pytester.runpytest("-p", "no:cacheprovider", "--show-capture=no")
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*- Story -*", "*Then it fails*"])


# -- answer with a function -----------------------------------------------------------------------------------------
TOTALS = {"o-1": 1000, "o-2": 2000, "o-3": 3000}


def get(oid):
    return ddb().get_item(TableName="orders", Key={"pk": {"S": f"ORDER#{oid}"}})["Item"]


def test_one_function_answers_every_order():
    with Kit() as kit:
        kit.answer("dynamodb.GetItem", lambda r: {"Item": {"total": TOTALS[r["Key"]["pk"][6:]]}}, plain=True)
        assert [get(o)["total"] for o in TOTALS] == [{"N": "1000"}, {"N": "2000"}, {"N": "3000"}]
    assert [c.stub for c in kit.calls] == ["answer dynamodb.GetItem"] * 3


def test_without_plain_the_function_sees_and_returns_typed_values():
    with Kit() as kit:
        kit.answer("dynamodb.GetItem", lambda r: {"Item": {"pk": r["Key"]["pk"], "n": {"N": "7"}}})
        assert get("o-1") == {"pk": {"S": "ORDER#o-1"}, "n": {"N": "7"}}


def test_the_function_gets_a_copy_of_the_request():
    def nosy(r):
        r["Key"]["pk"] = "changed"
        return {}

    with Kit() as kit:
        kit.answer("dynamodb.GetItem", nosy, plain=True)
        ddb().get_item(TableName="orders", Key={"pk": {"S": "ORDER#o-1"}})
    assert kit.calls[0].request["Key"]["pk"] == {"S": "ORDER#o-1"}


def test_an_error_in_the_function_names_it():
    kit = Kit()
    kit.answer("dynamodb.GetItem", lambda r: {"Item": {"total": TOTALS[r["Key"]["pk"][6:]]}}, plain=True, name="totals")
    with pytest.raises(MockError, match=r"answer totals raised KeyError: 'o-9'"), kit:
        get("o-9")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_an_error_in_the_function_in_another_thread_fails_the_test():
    kit = Kit()
    kit.answer("dynamodb.GetItem", lambda r: 1 / 0, plain=True, lenient=True)
    with pytest.raises(MockError, match="answer dynamodb.GetItem raised ZeroDivisionError"), kit:
        worker = threading.Thread(target=lambda: get("o-1"))
        worker.start()
        worker.join()


def test_what_the_function_returns_is_checked_against_the_botocore_shape():
    kit = Kit()
    kit.answer("dynamodb.GetItem", lambda r: {"Item": "not a map"})
    with pytest.raises(MockError, match="does not fit the botocore shape"), kit:
        get("o-1")


def test_match_times_and_lenient_work_as_for_stubs():
    kit = Kit()
    kit.answer("dynamodb.GetItem", lambda r: {}, plain=True, match={"Key": {"pk": "ORDER#o-1"}}, times=1)
    with kit:
        get_item = ddb().get_item
        with pytest.raises(MockError, match=r"match.Key.pk"):
            get_item(TableName="orders", Key={"pk": {"S": "ORDER#o-2"}})
        get_item(TableName="orders", Key={"pk": {"S": "ORDER#o-1"}})
        with pytest.raises(MockError, match="used up"):
            get_item(TableName="orders", Key={"pk": {"S": "ORDER#o-1"}})
    unused = Kit(settle=0)
    unused.answer("dynamodb.GetItem", lambda r: {})
    with pytest.raises(MockError, match=r"unused stub answer dynamodb.GetItem"), unused:
        pass
    with Kit() as kit:
        kit.answer("dynamodb.GetItem", lambda r: {}, lenient=True)


def test_answer_is_for_aws_http_stubs_have_template():
    with pytest.raises(MockError, match="answer takes an AWS target"):
        Kit().answer("GET /v1/orders/{id}", lambda r: {})


def test_timeout_and_after_together_wait_for_the_call_then_watch_for_more():
    """One line for 'exactly once, from another thread': wait up to timeout for it, then after seconds more."""
    with Kit() as kit:
        kit.load_doc(refund_stubs())

        def twice():
            time.sleep(0.2)
            sqs().send_message(QueueUrl=Q, MessageBody="{}")
            time.sleep(0.1)
            sqs().send_message(QueueUrl=Q, MessageBody="{}")

        worker = threading.Thread(target=twice)
        worker.start()
        try:
            with pytest.raises(MockError, match=r"wanted exactly 1 call, got 2 .*\(waited up to 2 s, then 0.5 s\)"):
                kit.verify("sqs.SendMessage", timeout=2, after=0.5)
        finally:
            worker.join()


def test_timeout_and_after_pass_for_one_late_call():
    with Kit() as kit:
        kit.load_doc(refund_stubs())
        late = threading.Timer(0.2, lambda: sqs().send_message(QueueUrl=Q, MessageBody="{}"))
        late.start()
        try:
            kit.verify("sqs.SendMessage", timeout=2, after=0.2)
        finally:
            late.cancel()
            late.join()
