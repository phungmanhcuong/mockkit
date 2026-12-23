"""`include`, JSON as the content of a bucket's object, and reading back what moto holds."""

import json

import boto3
import pytest

from mockkit import Kit, MockError
from mockkit.spec import load

TOKEN = {
    "service": "ssm",
    "operation": "GetParameter",
    "response": {"Parameter": {"Value": "t-1"}},
}
WORLD = {
    "description": "the shop",
    "env": {"TABLE": "orders", "MAIL": "a@shop"},
    "resources": {
        "tables": {"orders": [], "prices": [{"pk": "kettle", "cents": 4200}]},
        "queues": ["ship", {"name": "slow", "delay_seconds": 5}],
    },
    "aws": [TOKEN],
}


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def write(**docs):
        for name, doc in docs.items():
            path = tmp_path / f"{name.replace('__', '/')}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(doc))
        return tmp_path

    return write


def test_a_file_builds_on_another_and_wins_where_both_speak(files):
    own = {
        "include": "world.json",
        "env": {"MAIL": "b@shop"},
        "resources": {"tables": {"orders": [{"pk": "o-1"}]}, "queues": [{"name": "ship", "delay_seconds": 9}]},
        "aws": [{**TOKEN, "times": 1, "response": {"Parameter": {"Value": "first"}}}],
    }
    base = files(world=WORLD, test=own)
    with Kit("test.json", base=base, settle=0, apply_env=False) as kit:
        assert kit.environment() == {"TABLE": "orders", "MAIL": "b@shop"}
        assert kit.items("orders") == [{"pk": "o-1"}]
        assert kit.items("prices") == [{"pk": "kettle", "cents": 4200}]
        sqs = boto3.client("sqs")
        delays = [
            sqs.get_queue_attributes(QueueUrl=kit.scene.names[f"queue.{q}"], AttributeNames=["DelaySeconds"])[
                "Attributes"
            ]["DelaySeconds"]
            for q in ("ship", "slow")
        ]
        assert delays == ["9", "5"]
        ssm = boto3.client("ssm")
        assert [ssm.get_parameter(Name="t")["Parameter"]["Value"] for _ in range(2)] == ["first", "t-1"]


def test_an_included_stub_nobody_used_is_named_with_its_own_file(files):
    base = files(world={"aws": [TOKEN]}, test={"include": ["world.json"]})
    with pytest.raises(MockError, match=r"unused stub world.json#aws\[0\]"):
        with Kit("test.json", base=base, settle=0):
            pass


def test_paths_in_an_included_file_count_from_that_file(files):
    base = files(
        shared__world={
            "include": "deeper/more.json",
            "policy": "role.json",
            "resources": {"buckets": {"docs": {"x": {"file": "x.txt"}}}},
        },
        shared__role={"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]},
        shared__deeper__more={"env": {"FROM": "deeper"}},
        mocks__test={"include": "../shared/world.json"},
    )
    (base / "shared/x.txt").write_text("content")
    with Kit("mocks/test.json", base=base, settle=0, apply_env=False) as kit:
        assert kit.objects("docs") == {"x": "content"}
        assert kit.environment() == {"FROM": "deeper"}
        assert kit.aws.access.policy


@pytest.mark.parametrize(
    "docs, says",
    [
        ({"test": {"include": "none.json"}}, "none.json"),
        ({"test": {"include": 5}}, "`include` is a file or a list of files"),
        ({"test": {"include": []}}, "`include` is a file or a list of files"),
        ({"test": {"include": "a.json"}, "a": {"include": "test.json"}}, r"circle: test.json -> a.json"),
        ({"test": {"include": "a.json"}, "a": {"awz": []}}, r"a.json: unknown top-level key\(s\) \['awz'\]"),
    ],
)
def test_a_mistake_in_include_is_an_error_when_the_file_loads(files, docs, says):
    with pytest.raises(MockError, match=says):
        load(files(**docs) / "test.json")


def test_an_included_file_is_no_orphan(pytester):
    pytester.makeini("[pytest]\nmockkit_auto = true\nmockkit_offline = true")
    pytester.makepyfile(test_shop="import os\n\ndef test_a(mockkit):\n    assert os.environ['T'] == 'orders'\n")
    folder = pytester.mkdir("mocks") / "test_shop"
    folder.mkdir()
    (folder / "test_a.json").write_text('{"include": "world.json"}')
    (folder / "world.json").write_text('{"env": {"T": "orders"}}')
    pytester.runpytest().assert_outcomes(passed=1)
    (folder / "stray.json").write_text("{}")
    assert "no test in test_shop.py uses ['stray.json']" in pytester.runpytest().stdout.str()


def test_json_content_is_written_as_json_and_compared_as_json(files):
    doc = {
        "resources": {"buckets": {"docs": {"in.json": {"$json": {"id": "ấm", "n": 2}}}}},
        "expect": {"buckets": {"docs": {"in.json": {"$json": {"id": {"$regex": "^ấ"}, "n": 2}}, "t": "text"}}},
    }
    base = files(test=doc)

    def run(body, text="text"):
        with Kit("test.json", base=base, settle=0) as kit:
            s3 = boto3.client("s3")
            assert kit.objects("docs") == {"in.json": {"id": "ấm", "n": 2}}
            s3.put_object(Bucket="docs", Key="in.json", Body=body)
            s3.put_object(Bucket="docs", Key="t", Body=text)

    run('{ "n": 2,\n "id": "ấ" }')  # other spaces and order: the same JSON
    for body in ('{"id": "ấ", "n": 3}', '{"id": "ấ"}', "no json", b"\xff"):
        with pytest.raises(MockError, match="expect.buckets.docs: the bucket holds"):
            run(body)
    with pytest.raises(MockError, match="expect.buckets.docs"):
        run('{"id": "ấ", "n": 2}', text="other")


def test_what_moto_holds_is_read_without_a_call_a_permission_or_weather(files):
    base = files(
        test={"resources": {"tables": {"t": [{"pk": "a", "n": 1.5}]}, "queues": ["q"], "buckets": {"docs": {}}}}
    )
    nothing = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "*", "Resource": "*"}]}
    with Kit("test.json", base=base, settle=0, policy=nothing, weather="rough", seed=1) as kit:
        with kit.as_role():
            assert kit.items("t") == [{"pk": "a", "n": 1.5}]
            assert kit.messages("q") == [] and kit.objects("docs") == {}
        assert kit.calls == [] and kit.weather.applied == []
    with Kit("test.json", base=base, settle=0) as kit:
        sqs, s3 = boto3.client("sqs"), boto3.client("s3")
        url = sqs.get_queue_url(QueueName="q")["QueueUrl"]
        sqs.send_message(QueueUrl=url, MessageBody='{"id": 1}')
        sqs.send_message(QueueUrl=url, MessageBody="42")
        s3.put_object(Bucket="docs", Key="raw", Body=b"\xff\x00")
        assert kit.messages("q") == [{"id": 1}, "42"] == kit.messages("q")
        assert kit.objects("docs") == {"raw": b"\xff\x00"}
    with pytest.raises(MockError, match="this needs moto for dynamodb"):
        Kit(settle=0).items("t")


def test_a_file_that_two_files_include_counts_once(files):
    named = {**TOKEN, "name": "token"}
    base = files(
        token={"aws": [named], "resources": {"queues": ["q"]}},
        a={"include": "token.json", "env": {"A": "1"}},
        b={"include": "token.json", "env": {"B": "2"}},
        test={"include": ["a.json", "b.json"]},
    )
    with Kit("test.json", base=base, settle=0, apply_env=False) as kit:
        assert kit.environment() == {"A": "1", "B": "2"}
        boto3.client("ssm").get_parameter(Name="x")
    with Kit("a.json", "b.json", base=base, settle=0, apply_env=False):  # two files of one marker
        boto3.client("ssm").get_parameter(Name="x")


def test_each_files_stubs_keep_to_the_contract_of_their_own_file(files):
    def contract(path):
        paths = {path: {"get": {"responses": {"200": {"description": "ok"}}}}}
        return {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": paths}

    def stub(path):
        return {"method": "GET", "path": path, "lenient": True}

    base = files(
        spec_a=contract("/a"),
        spec_b=contract("/b"),
        free={"http": [stub("/free")]},
        b={"openapi": "spec_b.json", "http": [stub("/b")]},
        good={"include": ["free.json", "b.json"], "openapi": "spec_a.json", "http": [stub("/a")]},
        bad={"include": "wrong.json", "http": [stub("/a")]},
        wrong={"openapi": "spec_b.json", "http": [stub("/a")]},
    )
    kit = Kit("good.json", base=base, settle=0)
    assert ["_spec" in e for e in kit.http.entries] == [True, False, True]
    with pytest.raises(MockError, match="mock file breaks its contract"):
        Kit("bad.json", base=base, settle=0)


def test_recording_filling_and_the_age_check_know_included_files(files):
    old = {"botocore": "1.2.3", "date": "2015-01-01", "mockkit": "0.1", "regions": []}
    todo = {"service": "ssm", "operation": "GetParameter", "response": {"$todo": "fill in"}}
    base = files(
        old={"aws": [TOKEN], "recorded": old},
        test={"include": "old.json", "env": {"A": "1"}},
        open={"aws": [todo]},
        filling={"include": "open.json"},
    )
    with pytest.raises(MockError, match="old.json: .*Record it again"):
        Kit("test.json", base=base, settle=0, strict_age=True)
    with pytest.raises(MockError, match="a file with `include` cannot be recorded into"):
        Kit("test.json", base=base, settle=0, record=True)
    assert Kit("filling.json", base=base, settle=0, fill=True).aws.entries == []
    with pytest.raises(MockError, match="todo"):
        Kit("filling.json", base=base, settle=0)


def test_a_notification_both_files_declare_is_one(files):
    wired = {"queues": ["q"], "buckets": {"docs": {}}, "notifications": [{"bucket": "docs", "to": "q"}]}
    base = files(world={"resources": wired}, test={"include": "world.json", "resources": wired})
    with Kit("test.json", base=base, settle=0) as kit:
        boto3.client("s3").put_object(Bucket="docs", Key="a", Body=b"")
        assert len([m for m in kit.messages("q") if "Records" in m]) == 1


QUEUE_LISTS = [[["q"]], [{"name": []}]]


@pytest.mark.parametrize("wrong", [{"aws": 5}, *({"resources": {"queues": q}} for q in QUEUE_LISTS)])
def test_a_wrong_type_next_to_include_is_said_in_words(files, wrong):
    base = files(world={"resources": {"queues": ["q"]}}, test={"include": "world.json", **wrong})
    with pytest.raises(MockError, match="test.json"):
        Kit("test.json", base=base, settle=0)


def test_mockkit_check_reads_what_a_file_includes(files, capsys):
    from mockkit.cli import main

    base = files(world={"aws": [{**TOKEN, "operation": "GetParamter"}]}, test={"include": "world.json"}, fine=WORLD)
    assert main(["check", str(base / "test.json")]) == 2
    assert "world.json#aws[0]" in capsys.readouterr().err
    assert main(["check", str(base / "fine.json")]) == 0
