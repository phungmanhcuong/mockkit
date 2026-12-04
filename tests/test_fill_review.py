"""0.6 review rounds (R3 and later): each test failed before its fix."""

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


def test_no_fill_message_when_no_file_was_written(proj):
    proj.makepyfile(test_it="import pytest, rv_app\n@pytest.mark.mockkit\ndef test_it():\n    rv_app.get('a')\n")
    out = proj.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill").stdout.str()
    assert "needs a mock file" in out and "Fill in each $todo in these files" not in out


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
