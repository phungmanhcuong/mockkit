import json

import pytest
import trustme  # noqa: F401 - loaded now: pytester restores sys.modules after each in-process run, and a library

# first imported inside one is imported again later, with new classes (cryptography then fails to find extensions)

pytest_plugins = ["pytester"]


def pytest_sessionfinish(session, exitstatus):
    """CI sets MOCKKIT_NO_SKIPS=1: a skipped test (a missing optional package, a skip mark added to get green) fails
    the run, and so does an xfailed one (`xfail(run=False)` never runs the test). Locally both stay what they are."""
    import os

    if not os.environ.get("MOCKKIT_NO_SKIPS"):
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped, xfailed = (len(reporter.stats.get(k, [])) if reporter else 0 for k in ("skipped", "xfailed"))
    if (skipped or xfailed) and session.exitstatus == 0:
        session.exitstatus = 1
        print(f"\nMOCKKIT_NO_SKIPS: {skipped} test(s) were skipped, {xfailed} xfailed; in CI both are failures")


@pytest.fixture(autouse=True, scope="session")
def _no_real_aws():
    """A call that gets past mockkit and moto (e.g. from a thread that outlived its test) must never reach AWS."""
    import botocore.endpoint

    real = botocore.endpoint.Endpoint._send
    from urllib.parse import urlsplit

    def refuse(self, request):
        host = urlsplit(request.url).hostname or ""
        if host == "localhost" or host.endswith(".localhost") or _loopback(host):  # a fake endpoint on this machine
            return real(self, request)
        raise AssertionError(f"mockkit's tests tried a real AWS call: {request.method} {request.url}")

    botocore.endpoint.Endpoint._send = refuse
    yield
    botocore.endpoint.Endpoint._send = real


@pytest.fixture(autouse=True)
def _fake_aws(monkeypatch):
    """No real credentials or endpoints leak into the library's own tests."""
    for k in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def write(tmp_path):
    """write("name.json", {...}) -> path; dicts become JSON."""

    def _w(name, content):
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content if isinstance(content, str) else json.dumps(content))
        return p

    return _w


def _loopback(host):
    import ipaddress

    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture
def weak_stubs(request, monkeypatch):
    """For tests about something else, whose inner tests use stubs without a `match` on purpose: `mockkit_weak = off`.
    What that check does is in test_weak.py."""
    if "pytester" in request.fixturenames:
        request.getfixturevalue("pytester")  # it clears the variable when it starts
        monkeypatch.setenv("PYTEST_ADDOPTS", "-o mockkit_weak=off")
