"""Weather (design G) as pytest users switch it on: --mockkit-weather and --mockkit-seed, the marker, a mock file."""

import itertools
import json
import re

import pytest

from mockkit.weather import Weather

pytestmark = pytest.mark.usefixtures("weak_stubs")  # the stubs here are weak on purpose

APP = """
    import boto3

    def send(*bodies):
        entries = [{"Id": b, "MessageBody": b} for b in bodies]
        sqs, url = boto3.client("sqs", region_name="us-east-1"), "https://sqs.us-east-1.amazonaws.com/123456789012/q"
        return len(sqs.send_message_batch(QueueUrl=url, Entries=entries)["Successful"])

    def handler(event, context):
        return boto3.client("dynamodb", region_name="us-east-1").describe_table(TableName="t")["Table"]["TableName"]
"""
TEST = """
    import pytest, weather_shop

    pytestmark = pytest.mark.mockkit("three.json")

    def test_first(mockkit):
        assert weather_shop.send("a", "b", "c") == 3

    def test_second(mockkit):
        assert weather_shop.send("a", "b", "c") == 3
"""
THREE = {
    "service": "sqs",
    "operation": "SendMessageBatch",
    "response": {"Successful": [{"Id": i, "MessageId": f"m-{i}", "MD5OfMessageBody": "x"} for i in "abc"]},
}


@pytest.fixture
def run(pytester):
    pytester.makepyfile(weather_shop=APP)
    pytester.makefile(".json", three=json.dumps({"aws": [THREE]}))

    def _run(*args, test=TEST):
        pytester.makepyfile(test_rough_it=test)
        return pytester.runpytest("-p", "no:cacheprovider", *args)

    return _run


def weather_of(result, test):
    """What the report of a failed test says was done."""
    lines = result.outlines[
        result.outlines.index(next(ln for ln in result.outlines if re.match(rf"_+ {test} _+", ln))) :
    ]
    start = next(i for i, ln in enumerate(lines) if ln.startswith("weather rough"))
    end = next(i for i, ln in enumerate(lines) if ln.startswith("again: "))
    return lines[start : end + 1]


def test_rough_finds_the_batch_that_is_not_checked_and_prints_seed_effects_and_command(run):
    run().assert_outcomes(passed=2)
    r = run("--mockkit-weather=partial_batch", "--mockkit-seed=3")
    r.assert_outcomes(failed=2)
    r.stdout.fnmatch_lines(
        [
            "mockkit weather: partial_batch, seed 3 (again: --mockkit-weather=partial_batch --mockkit-seed=3)",
            "*mockkit weather*",
            "weather partial_batch, seed 3; applied:",
            '  partial_batch: sqs.SendMessageBatch did not do entry * of Entries: {"Id": *',
            'again: pytest "test_rough_it.py::test_first" --mockkit-weather=partial_batch --mockkit-seed=3',
        ]
    )


def test_a_seed_is_drawn_and_shown_when_none_is_given(run):
    seeds = set()
    for _ in range(3):
        r = run("--mockkit-weather=rough")
        header = next(ln for ln in r.outlines if ln.startswith("mockkit weather: rough"))
        seeds.add(re.search(r"seed (\d+)", header)[1])
    assert len(seeds) > 1
    assert not [ln for ln in run().outlines if "mockkit weather" in ln]


def rough_seed():
    """A seed with which the batch of both tests is cut."""
    for seed in itertools.count():
        both = [Weather("rough", seed, node=f"test_rough_it.py::test_{n}") for n in ("first", "second")]
        if all(w._drawn("partial_batch", "sqs.SendMessageBatch") == 1 for w in both):
            return seed


def test_one_test_alone_or_under_xdist_meets_the_same_weather(run):
    args = ("--mockkit-weather=rough", f"--mockkit-seed={rough_seed()}")
    whole = run(*args)
    whole.assert_outcomes(failed=2)
    alone = run("test_rough_it.py::test_second", *args)
    assert weather_of(alone, "test_second") == weather_of(whole, "test_second")
    spread = run("-n2", *args)
    spread.assert_outcomes(failed=2)
    for test in ("test_first", "test_second"):
        assert weather_of(spread, test) == weather_of(whole, test)


def test_xdist_workers_take_the_drawn_seed_of_the_run(run):
    r = run("-n2", "--mockkit-weather=partial_batch")
    r.assert_outcomes(failed=2)
    text = r.stdout.str()
    (seed,) = re.findall(r"^mockkit weather: partial_batch, seed (\d+)", text, re.M) or ["not in the header"]
    assert re.findall(r"^weather partial_batch, seed (\d+)", text, re.M) == [seed, seed]


def test_the_marker_wins_over_a_file_and_a_file_over_the_command_line(run, pytester):
    pytester.makefile(".json", calm=json.dumps({"weather": "calm"}), rough=json.dumps({"weather": ["throttle"]}))
    test = """
        import pytest, weather_shop

        def effects(kit):
            return kit.weather.name, kit.weather.seed

        def test_run(mockkit):
            assert effects(mockkit) == ("reorder", 5)

        @pytest.mark.mockkit("calm.json")
        def test_file(mockkit):
            assert effects(mockkit) == ("calm", 5)

        @pytest.mark.mockkit("calm.json", weather=["throttle", "duplicate"], seed=9)
        def test_marker(mockkit):
            assert effects(mockkit) == ("throttle,duplicate", 9)

        @pytest.mark.mockkit("rough.json", weather="calm")
        def test_calm_marker(mockkit):
            assert effects(mockkit) == ("calm", 5)
    """
    run("--mockkit-weather=reorder", "--mockkit-seed=5", test=test).assert_outcomes(passed=4)


@pytest.mark.parametrize("wrong", ["storm", "rough,calm", ""])
def test_a_misspelt_weather_stops_the_run(run, wrong):
    r = run(f"--mockkit-weather={wrong}")
    assert r.ret == pytest.ExitCode.USAGE_ERROR
    r.stderr.fnmatch_lines(["*--mockkit-weather: weather is calm, rough, or a list of duplicate, *"])


def test_a_misspelt_marker_fails_its_test(run):
    test = 'import pytest\n@pytest.mark.mockkit(weather="storm")\ndef test_x(mockkit): pass'
    run(test=test).stdout.fnmatch_lines(["*weather is calm, rough, or a list of*got 'storm'*"])


def test_the_calls_of_the_test_file_and_the_conftest_are_left_alone(run, pytester):
    pytester.makeconftest("""
        import boto3, pytest

        @pytest.fixture
        def rows(mockkit):
            mockkit.table("t", region="us-east-1")
            client = boto3.client("dynamodb", region_name="us-east-1")
            client.batch_write_item(RequestItems={"t": [{"PutRequest": {"Item": {"pk": {"S": i}}}} for i in "abc"]})
            return client
    """)
    test = """
        import boto3, pytest, weather_shop
        from botocore.config import Config

        @pytest.mark.mockkit(moto=["dynamodb"])
        def test_x(mockkit, rows):
            assert rows.scan(TableName="t")["Count"] == 3
            once = Config(retries={"total_max_attempts": 1})
            mine = boto3.client("dynamodb", region_name="us-east-1", config=once)
            mine.delete_item(TableName="t", Key={"pk": {"S": "a"}})
            assert "Item" not in mine.get_item(TableName="t", Key={"pk": {"S": "a"}})
            for name in "de":
                mine.put_item(TableName="t", Item={"pk": {"S": name}})
            assert mockkit.weather.applied == []
            weather_shop.handler({}, None)
            assert [a.split()[1] for a in mockkit.weather.applied] == ["dynamodb.DescribeTable"]
    """
    run("--mockkit-weather=throttle,partial_batch,stale_read", test=test).assert_outcomes(passed=1)


def test_a_failure_found_at_the_end_of_the_test_shows_the_weather_too(run, pytester):
    get = {"service": "dynamodb", "operation": "GetItem", "response": {}}
    pytester.makefile(".json", unused=json.dumps({"aws": [get]}))
    test = 'import pytest\n@pytest.mark.mockkit("unused.json")\ndef test_x(mockkit): pass'
    r = run("--mockkit-weather=rough", "--mockkit-seed=1", test=test)
    r.assert_outcomes(passed=1, errors=1)
    r.stdout.fnmatch_lines(["weather rough, seed 1; applied: nothing, so the weather is not the reason"])


def test_a_json_case_has_the_weather_of_the_run(run, pytester):
    describe = {"service": "dynamodb", "operation": "DescribeTable", "response": {"Table": {"TableName": "t"}}}
    pytester.makefile(".json", table=json.dumps({"aws": [describe]}))
    case = {
        "name": "a table",
        "lambda": "weather_shop:handler",
        "event": {},
        "mocks": "table.json",
        "output": "another",
    }
    pytester.makefile(".cases.json", app=json.dumps({"path": ["."], "cases": [case]}))
    r = run("--mockkit-weather=throttle", "--mockkit-seed=1", "app.cases.json")
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["weather throttle, seed 1; applied:", "  throttle: dynamodb.DescribeTable got *"])
    r.stdout.fnmatch_lines(['again: pytest "app.cases.json::a table" --mockkit-weather=throttle --mockkit-seed=1'])
