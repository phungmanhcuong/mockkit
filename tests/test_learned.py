"""Features adopted from similar projects (LOG-229). Each test was written first and failed on the code before."""

import time

import requests

from mockkit import HttpMock


# A. The marker alone activates the mocks (measured: marker without the fixture sent calls to real AWS)
def test_marker_without_fixture_still_mocks(pytester, monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")  # if not mocked: connection refused, never AWS
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    pytester.makefile(
        ".json", s='{"aws": [{"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["tbl"]}}]}'
    )
    pytester.makepyfile("""
        import boto3, pytest

        @pytest.mark.mockkit("s.json")
        def test_no_fixture_argument():
            c = boto3.client("dynamodb", region_name="ap-southeast-1")
            assert c.list_tables()["TableNames"] == ["tbl"]
    """)
    pytester.runpytest("-p", "no:cacheprovider").assert_outcomes(passed=1)


# B. Starting and stopping the HTTP server is fast (measured: stop() took 0.502 s)
def test_http_server_start_and_stop_are_fast():
    m = HttpMock([{"method": "GET", "path": "/x", "json": {}}])
    t = time.perf_counter()
    m.start()
    requests.get(m.url + "/x", timeout=5)
    m.stop()
    assert time.perf_counter() - t < 0.15
