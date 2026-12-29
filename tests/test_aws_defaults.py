"""A first test needs no Region and no keys: they are filled in when they are missing, and never in place of what a
project sets for its tests."""

import os
import subprocess
import sys

import pytest

APP = """
import boto3, os
early = boto3.client("sqs")
def make(client=None): return (client or boto3.client("sqs")).create_queue(QueueName="q")["QueueUrl"]
def region(): return boto3.client("sqs").meta.region_name
def keys():
    c = boto3.Session().get_credentials()
    return c.access_key, c.token
"""
REAL = "AKIA" + "ABCDEFGH12345678"


@pytest.fixture
def run(tmp_path):
    """run(tests, NAME=value) -> outcome text of a new pytest process with only these variables of AWS."""

    def _run(source, ini="", conftest="", **env):
        tmp_path.joinpath("pytest.ini").write_text(f"[pytest]\n{ini}\n")
        tmp_path.joinpath("first_app.py").write_text(APP)
        tmp_path.joinpath("conftest.py").write_text(conftest)
        head = "import os, pytest, boto3, first_app as app\nmoto = pytest.mark.mockkit(moto=['sqs'])\n"
        tmp_path.joinpath("test_first.py").write_text(head + source)
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "PYTEST_", "COV_"))}
        clean |= {"HOME": str(tmp_path), "AWS_EC2_METADATA_DISABLED": "true", "PYTHONDONTWRITEBYTECODE": "1", **env}
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short"]
        done = subprocess.run(cmd, cwd=tmp_path, env=clean, capture_output=True, text=True, timeout=60)
        return done.stdout

    return _run


def test_nothing_is_set_up(run):
    out = run(
        "def test_region(mockkit):\n    assert app.region() == 'us-east-1'\n"
        "@moto\ndef test_moto():\n    assert 'us-east-1' in app.make()\n"
        "@moto\ndef test_a_client_made_when_the_file_is_loaded():\n    assert app.make(app.early)\n"
        "def test_sign(mockkit):\n"
        "    s3 = boto3.client('s3')\n"
        "    assert 'testing' in s3.generate_presigned_url('get_object', Params={'Bucket': 'b', 'Key': 'k'})\n"
        "def test_the_code_does_not_see_a_region(mockkit):\n    assert 'AWS_DEFAULT_REGION' not in os.environ\n"
    )
    assert "5 passed" in out, out


def test_what_the_project_sets_stays(run):
    conftest = (
        "import os, pytest\nos.environ.setdefault('AWS_DEFAULT_REGION', 'eu-west-1')\n"
        "@pytest.fixture(autouse=True)\ndef keys(monkeypatch):\n    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'mine')\n"
        "    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 's')\n    monkeypatch.setenv('AWS_SESSION_TOKEN', 't')\n"
    )
    test = "def test_x(mockkit):\n    assert (app.region(), app.keys()) == ('eu-west-1', ('mine', 't'))\n"
    out = run(test, conftest=conftest)
    assert "1 passed" in out, out
    env = "@pytest.mark.mockkit(env={'AWS_DEFAULT_REGION': 'eu-north-1', 'AWS_ACCESS_KEY_ID': 'marker'})\n"
    out = run(f"{env}def test_x(mockkit):\n    assert (app.region(), app.keys()[0]) == ('eu-north-1', 'marker')\n")
    assert "1 passed" in out, out


@pytest.mark.parametrize(
    "conftest",
    [
        f"import os\nos.environ['AWS_ACCESS_KEY_ID'] = {REAL!r}\nos.environ['AWS_SECRET_ACCESS_KEY'] = 's'\n",
        "import pytest\n@pytest.fixture(autouse=True)\ndef keys(monkeypatch):\n"
        f"    monkeypatch.setenv('AWS_ACCESS_KEY_ID', {REAL!r})\n"
        "    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 's')\n",
    ],
    ids=["when it is loaded", "in a fixture"],
)
def test_a_key_that_a_project_sets_stays_whatever_its_form(run, conftest):
    """Signature tests use such keys."""
    out = run("def test_x(mockkit):\n    assert app.keys()[0][:4] == 'AKIA'\n", conftest=conftest)
    assert "1 passed" in out, out


def test_real_keys_of_the_shell_do_not_reach_a_test(run):
    test = "def test_x(mockkit):\n    assert app.keys() == ('testing', None)\n"
    shell = {"AWS_ACCESS_KEY_ID": REAL, "AWS_SECRET_ACCESS_KEY": "s", "AWS_SESSION_TOKEN": "t"}
    out = run(test, **shell)
    assert "1 passed" in out, out


def test_a_profile_gives_its_region_and_not_its_keys(run, tmp_path):
    tmp_path.joinpath(".aws").mkdir()
    tmp_path.joinpath(".aws/config").write_text("[profile work]\nregion = eu-west-3\n")
    tmp_path.joinpath(".aws/credentials").write_text(f"[work]\naws_access_key_id = {REAL}\naws_secret_access_key = s\n")
    test = "def test_x(mockkit):\n    assert (app.region(), app.keys()[0]) == ('eu-west-3', 'testing')\n"
    out = run(test, AWS_PROFILE="work")
    assert "1 passed" in out, out


def test_after_the_test_the_shell_is_as_before(run):
    out = run(
        "def test_a(mockkit):\n    pass\ndef test_b():\n    assert os.environ['AWS_ACCESS_KEY_ID'][:4] == 'AKIA'\n",
        AWS_ACCESS_KEY_ID=REAL,
        AWS_SECRET_ACCESS_KEY="s",
    )
    assert "2 passed" in out, out


@pytest.mark.parametrize("mark", ["aws=False", "leave=['sqs']"])
def test_another_tool_gets_the_keys_of_the_shell(run, mark):
    test = f"@pytest.mark.mockkit({mark})\ndef test_x(mockkit):\n    assert app.keys()[0].startswith('AKIA')\n"
    out = run(test, AWS_ACCESS_KEY_ID=REAL, AWS_SECRET_ACCESS_KEY="s")
    assert "1 passed" in out, out


def test_keys_of_another_form_are_not_taken_for_real_ones(run):
    out = run(
        "def test_x(mockkit):\n    assert app.keys()[0] == 'local'\n",
        AWS_ACCESS_KEY_ID="local",
        AWS_SECRET_ACCESS_KEY="s",
    )
    assert "1 passed" in out, out


def test_switched_off(run):
    out = run("def test_x(mockkit):\n    app.region()\n", ini="mockkit_fake_aws = false")
    assert "NoRegionError" in out
