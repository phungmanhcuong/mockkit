"""0.6 review rounds (R3 and later): each test failed before its fix."""

import json
import os

import pytest

from mockkit.paste import tidy

R = "ap-southeast-1"


# -- R3: suggested stubs ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["https://sqs.us-east-1.amazonaws.com/123456789012/orders", "20261204", "12345678"])
def test_digits_only_stay_exact_an_account_or_a_date_is_not_random(value):
    assert tidy(value) == value


def test_a_random_hex_id_still_becomes_a_pattern():
    assert tidy("o-3f2a9c1b") == {"$regex": "^o\\-[0-9a-f]{8}$"}


def test_an_uppercase_uuid_becomes_a_pattern():
    rule = tidy("550E8400-E29B-41D4-A716-446655440000")
    assert rule == {"$regex": "^[0-9A-Fa-f-]{36}$"}


def test_a_dollar_key_in_a_request_is_not_turned_into_an_operator():
    rule = tidy({"filter": {"$gt": 5}, "n": 1})
    assert rule["filter"] == {"$exists": True} and rule["n"] == 1


# -- R3: --mockkit-fill -----------------------------------------------------------------------------------------------
APP = """
import boto3
def get(key):
    return boto3.client("dynamodb", region_name="ap-southeast-1").get_item(TableName="t", Key={"pk": {"S": key}})
"""


@pytest.fixture
def proj(pytester, monkeypatch):
    pytester.makepyfile(rv_app=APP)
    pytester.makeini("[pytest]\nmockkit_settle = 0.2")
    monkeypatch.syspath_prepend(pytester.path)
    for k, v in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": R}.items():
        monkeypatch.setenv(k, v)
    return pytester


def test_fill_says_how_many_todo_are_left_when_nothing_new_was_added(proj):
    proj.makepyfile(
        test_it='import pytest, rv_app\n@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    rv_app.get("a")\n'
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill")
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill").stdout.str()
    assert "mocks/x.json: 1 $todo left" in out


def test_fill_names_files_from_the_project_root_so_two_folders_do_not_merge(proj):
    body = 'import pytest, rv_app\n@pytest.mark.mockkit("mocks/x.json")\ndef test_{k}():\n    rv_app.get("{k}")\n'
    for k in ("a", "b"):
        (proj.path / k).mkdir()
        (proj.path / k / f"test_{k}.py").write_text(body.format(k=k))
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill").stdout.str()
    assert "a/mocks/x.json" in out and "b/mocks/x.json" in out


def test_fill_with_a_bare_marker_writes_the_tests_own_file(proj):
    proj.makepyfile(test_it="import pytest, rv_app\n@pytest.mark.mockkit\ndef test_it():\n    rv_app.get('a')\n")
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill").stdout.str()
    assert "added 1 stub to mocks/test_it/test_it.json" in out  # 0.7: the test's own file, found by its name


# -- R3: mockkit_offline and env= -------------------------------------------------------------------------------------
def test_record_in_ci_is_refused_before_any_code_is_imported(proj, monkeypatch):
    monkeypatch.setenv("CI", "1")
    monkeypatch.delenv("MOCKKIT_ALLOW_RECORD", raising=False)
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makeconftest("raise SystemExit('conftest imported')")
    res = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-record")
    text = res.stdout.str() + res.stderr.str()
    assert "refused when CI is set" in text and "conftest imported" not in text


def test_offline_is_undone_even_when_the_root_conftest_fails(proj, monkeypatch):
    import botocore.endpoint

    monkeypatch.setenv("AWS_PROFILE", "prod")
    send = botocore.endpoint.Endpoint._send
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makeconftest("raise ImportError('broken conftest')")
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider")
    assert botocore.endpoint.Endpoint._send is send and os.environ["AWS_PROFILE"] == "prod"


def test_offline_clears_the_bedrock_token_and_an_empty_region(proj, monkeypatch):
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "real-secret")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "")
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makepyfile(
        test_it="import os\ndef test_it():\n    assert 'AWS_BEARER_TOKEN_BEDROCK' not in os.environ\n"
        "    assert os.environ['AWS_DEFAULT_REGION'] == 'us-east-1'\n"
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)
    assert os.environ["AWS_BEARER_TOKEN_BEDROCK"] == "real-secret"


def test_env_does_not_leak_when_the_test_also_uses_monkeypatch(proj, monkeypatch):
    monkeypatch.delenv("API_URL", raising=False)
    proj.makepyfile(
        test_it="""
import os, pytest
@pytest.mark.mockkit(env={"API_URL": "{url}"})
def test_a(monkeypatch, mockkit):
    monkeypatch.setenv("API_URL", "http://x")

def test_b():
    assert "API_URL" not in os.environ, os.environ["API_URL"]
"""
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=2)


@pytest.mark.parametrize("name", ["", "A=B", "A\\x00B"])
def test_a_bad_env_name_is_refused_with_a_clear_message(proj, name):
    proj.makepyfile(test_it=f'import pytest\n@pytest.mark.mockkit(env={{"{name}": "1"}})\ndef test_it():\n    pass\n')
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").stdout.str()
    assert "env= takes a dict of names to text" in out


# -- R4 ---------------------------------------------------------------------------------------------------------------
def test_fill_reports_todo_left_even_when_the_test_passed(proj):
    done = {"service": "dynamodb", "operation": "GetItem", "plain": True, "match": {"Key": {"pk": "a"}}, "response": {}}
    todo = {"service": "sqs", "operation": "SendMessage", "match": {}, "response": {"$todo": "x"}}
    (proj.path / "mocks").mkdir()
    (proj.path / "mocks/x.json").write_text(json.dumps({"aws": [done, todo]}))
    proj.makepyfile(
        test_it='import pytest, rv_app\n@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    rv_app.get("a")\n'
    )
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill")
    out.assert_outcomes(passed=1)
    assert "mocks/x.json: 1 $todo left" in out.stdout.str()


def test_fill_does_not_take_true_for_1():
    import pathlib
    import tempfile

    from mockkit.paste import append_stubs

    p = pathlib.Path(tempfile.mkdtemp()) / "x.json"
    p.write_text(
        json.dumps({"http": [{"method": "POST", "path": "/f", "match": {"json": {"flag": True}}, "json": {}}]})
    )
    added, _ = append_stubs(p, {"http": [{"method": "POST", "path": "/f", "match": {"json": {"flag": 1}}, "json": {}}]})
    assert added == 1


def test_fill_note_has_no_dot_dot_in_the_path(proj):
    (proj.path / "a").mkdir()
    (proj.path / "a/test_a.py").write_text(
        'import pytest, rv_app\n@pytest.mark.mockkit("../shared/x.json")\ndef test_a():\n    rv_app.get("a")\n'
    )
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill").stdout.str()
    note = next(line for line in out.splitlines() if line.startswith("added "))
    assert note == "added 1 stub to shared/x.json (1 $todo left)"


def test_env_value_with_a_null_byte_is_refused_before_the_mocks_start(proj):
    proj.makepyfile(test_it='import pytest\n@pytest.mark.mockkit(env={"A": "x\\x00y"})\ndef test_it():\n    pass\n')
    assert "env= takes a dict of names to text" in proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").stdout.str()


def test_offline_clears_more_credential_variables(proj, monkeypatch):
    for k in ("AWS_ACCOUNT_ID", "AWS_CREDENTIAL_EXPIRATION", "AWS_BEARER_TOKEN_SOMETHING"):
        monkeypatch.setenv(k, "real")
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makepyfile(
        test_it="import os\ndef test_it():\n"
        "    assert not [k for k in os.environ if k == 'AWS_CREDENTIAL_EXPIRATION'"
        " or k.startswith('AWS_BEARER_TOKEN_')]\n"
        "    assert os.environ['AWS_ACCOUNT_ID'] == '123456789012'  # 0.7: the real one is replaced by a fake one\n"
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)
    assert os.environ["AWS_BEARER_TOKEN_SOMETHING"] == "real" and os.environ["AWS_ACCOUNT_ID"] == "real"


def test_offline_lets_a_dot_localhost_name_through(proj, monkeypatch):
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makepyfile(
        test_it="""
import boto3, botocore, pytest
def test_it():
    c = boto3.client("sqs", region_name="ap-southeast-1", endpoint_url="http://queue.localhost:9")
    with pytest.raises(botocore.exceptions.EndpointConnectionError):
        c.list_queues()
"""
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)


def test_an_escaped_dollar_key_in_json_text_is_not_turned_into_json():
    rule = tidy('{"\\u0024regex": ".*"}', "MessageBody")
    assert not (isinstance(rule, dict) and "$json" in rule)


def test_an_id_in_an_http_path_becomes_a_placeholder():
    from mockkit.paste import http_stub

    assert http_stub("GET", "/orders/550e8400-e29b-41d4-a716-446655440000", {}, None)["path"] == "/orders/{id}"
    assert http_stub("GET", "/orders/o-3f2a9c1b/items", {}, None)["path"] == "/orders/{id}/items"
    assert http_stub("GET", "/v1/tracking/L-1", {}, None)["path"] == "/v1/tracking/L-1"


def test_a_secret_in_an_unmatched_query_is_not_printed(pytester):
    pytester.makefile(
        ".json", **{"mocks/q": '{"http": [{"method": "GET", "path": "/other", "lenient": true, "json": {}}]}'}
    )
    pytester.makepyfile(
        test_it="""
import urllib.error, urllib.request
import pytest
KEY = "sk_live_" + "999"  # built here, so the test's own source line never shows the secret
@pytest.mark.mockkit("mocks/q.json")
def test_it(mockkit):
    with pytest.raises(urllib.error.HTTPError) as e:  # 501: no stub
        urllib.request.urlopen(mockkit.url + "/pay?api_key=" + KEY, timeout=5)
    e.value.close()  # an open error response is reported as a warning, and warnings fail tests on CI
"""
    )
    out = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider").stdout.str()
    assert "no stub matched HTTP GET /pay" in out and "sk_live_999" not in out


# -- R5 ---------------------------------------------------------------------------------------------------------------
def test_escaped_secret_in_json_text_is_hidden_whole():
    assert tidy('["\\u0042earer tok12345"]', "Body") == {"$exists": True}


def test_nan_is_not_json():
    assert "$json" not in str(tidy('{"x": NaN}', "Body"))


def test_json_text_after_spaces_is_read_as_json():
    assert tidy('\n {"order": "o-1"}', "Body") == {"$json": {"order": "o-1"}}


def test_path_placeholders_do_not_repeat_a_name():
    from mockkit.paste import http_path

    assert http_path("/users/{id}/550e8400-e29b-41d4-a716-446655440000") == "/users/{id}/{id2}"


def test_offline_hides_the_old_boto_config_and_lets_any_127_address_through(proj, monkeypatch):
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makepyfile(
        test_it="""
import os, boto3, botocore, pytest
def test_it():
    assert os.environ["BOTO_CONFIG"] == os.devnull
    cfg = botocore.config.Config(connect_timeout=1, read_timeout=1, retries={"max_attempts": 1})
    c = boto3.client("sqs", region_name="ap-southeast-1", endpoint_url="http://127.0.0.2:9", config=cfg)
    with pytest.raises(Exception) as e:  # nothing listens there; what matters is that offline let it through
        c.list_queues()
    assert "mockkit_offline" not in str(e.value)
"""
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)


def test_fill_reports_todo_left_in_every_mock_file_once(proj):
    todo = {"service": "sqs", "operation": "SendMessage", "match": {}, "response": {"$todo": "x"}}
    (proj.path / "mocks").mkdir()
    (proj.path / "mocks/shared.json").write_text(json.dumps({"aws": [todo, dict(todo, match={"QueueUrl": "q"})]}))
    (proj.path / "mocks/own.json").write_text("{}")
    body = 'import pytest\n@pytest.mark.mockkit("mocks/own.json", "mocks/shared.json")\ndef test_{k}():\n    pass\n'
    proj.makepyfile(test_a=body.format(k="a"), test_b=body.format(k="b"))
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill").stdout.str()
    assert out.count("mocks/shared.json: 2 $todo left") == 1


# -- R6 ---------------------------------------------------------------------------------------------------------------
def test_the_fill_note_adds_up_stubs_per_file(proj):
    (proj.path / "mocks").mkdir()
    (proj.path / "mocks/x.json").write_text("{}")
    proj.makepyfile(
        test_it="""
import pytest, rv_app
@pytest.mark.mockkit("mocks/x.json")
def test_a():
    try:
        rv_app.get("a")
    except Exception:
        pass
    rv_app.get("b")
@pytest.mark.mockkit("mocks/x.json")
def test_b():
    pass
"""
    )
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill").stdout.str()
    assert "added 2 stubs to mocks/x.json (2 $todo left)" in out


def test_fill_does_not_add_a_copy_of_a_half_filled_stub(proj):
    proj.makepyfile(
        test_it='import pytest, rv_app\n@pytest.mark.mockkit("mocks/x.json")\ndef test_it():\n    rv_app.get("a")\n'
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill")
    p = proj.path / "mocks/x.json"
    doc = json.loads(p.read_text())
    doc["aws"][0]["name"] = "fetch"  # the user starts working on it, the $todo is still there
    p.write_text(json.dumps(doc))
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill")
    assert len(json.loads(p.read_text())["aws"]) == 1


def test_offline_hides_aws_credential_file(proj, monkeypatch):
    monkeypatch.setenv("AWS_CREDENTIAL_FILE", "/real/creds")
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makepyfile(test_it="import os\ndef test_it():\n    assert 'AWS_CREDENTIAL_FILE' not in os.environ\n")
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)


# -- R7 ---------------------------------------------------------------------------------------------------------------
def test_fill_does_not_copy_an_unfinished_stub_from_a_second_mock_file(proj):
    (proj.path / "mocks").mkdir()
    proj.makepyfile(
        test_it='import pytest, rv_app\n@pytest.mark.mockkit("mocks/a.json")\ndef test_it():\n    rv_app.get("a")\n'
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill")  # writes the GetItem stub into a.json
    (proj.path / "mocks/a.json").rename(proj.path / "mocks/shared.json")
    (proj.path / "mocks/a.json").write_text("{}")
    proj.makepyfile(
        test_it='import pytest, rv_app\n@pytest.mark.mockkit("mocks/a.json", "mocks/shared.json")\n'
        'def test_it():\n    rv_app.get("a")\n'
    )
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill")
    assert json.loads((proj.path / "mocks/a.json").read_text()) == {}


def test_the_fill_note_counts_todo_in_the_file_at_the_end(proj):
    (proj.path / "mocks").mkdir()
    (proj.path / "mocks/x.json").write_text("{}")
    body = 'import pytest, rv_app\n@pytest.mark.mockkit("mocks/x.json")\ndef test_{k}():\n    rv_app.get("{k}")\n'
    proj.makepyfile(test_a=body.format(k="a"), test_b=body.format(k="b"))
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill", "-n", "2").stdout.str()
    assert "added 2 stubs to mocks/x.json (2 $todo left)" in out


def test_offline_also_works_when_plugins_are_loaded_by_hand(proj, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("AWS_PROFILE", "prod")
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makeconftest('pytest_plugins = ["mockkit.pytest_plugin"]')
    proj.makepyfile(test_it="import os\ndef test_it():\n    assert 'AWS_PROFILE' not in os.environ\n")
    proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)
    assert os.environ["AWS_PROFILE"] == "prod"


def test_a_path_part_with_a_file_type_stays_exact():
    from mockkit.paste import http_path

    assert (
        http_path("/files/550e8400-e29b-41d4-a716-446655440000.json")
        == "/files/550e8400-e29b-41d4-a716-446655440000.json"
    )
    assert http_path("/orders/o-3f2a9c1b/items") == "/orders/{id}/items"


# -- R8 ---------------------------------------------------------------------------------------------------------------
def test_record_in_ci_is_refused_at_start_also_when_plugins_are_loaded_by_hand(proj, monkeypatch):
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("MOCKKIT_ALLOW_RECORD", raising=False)
    proj.makeconftest('pytest_plugins = ["mockkit.pytest_plugin"]')  # loaded late: the early hook is not called
    proj.makepyfile(test_it="def test_it():\n    pass\n")
    res = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-record")
    assert res.ret == pytest.ExitCode.USAGE_ERROR


# -- R9 ---------------------------------------------------------------------------------------------------------------
def test_a_bad_env_name_message_says_what_a_name_may_hold(proj):
    proj.makepyfile(test_it='import pytest\n@pytest.mark.mockkit(env={"A=B": "1"})\ndef test_it():\n    pass\n')
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").stdout.str()
    assert "a name is not empty and has no '=' or null character" in out


# -- R10 --------------------------------------------------------------------------------------------------------------
def test_offline_drops_a_default_boto3_session_made_before_it(proj):
    proj.makeini("[pytest]\nmockkit_offline = true")
    proj.makeconftest("")
    proj.makepyfile(test_it="import boto3\ndef test_it():\n    assert boto3.DEFAULT_SESSION is None\n")
    import boto3

    before = boto3.DEFAULT_SESSION = boto3.Session(region_name="eu-west-1")  # made before the run, maybe with real keys
    try:
        proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=1)
        assert boto3.DEFAULT_SESSION is before  # put back after the run
    finally:
        boto3.DEFAULT_SESSION = None


def test_a_misspelled_marker_option_is_refused(proj):
    proj.makepyfile(test_it='import pytest\n@pytest.mark.mockkit(evn={"A": "1"})\ndef test_it():\n    pass\n')
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider").stdout.str()
    assert "unknown option evn=" in out and "strict, moto, env" in out
