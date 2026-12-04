"""The pytest plugin as users see it: marker, fixture, strict teardown."""

import json

import pytest


def test_marker_fixture_and_strict_teardown(pytester):
    pytester.makefile(
        ".json",
        used=json.dumps(
            {"aws": [{"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": ["tbl"]}}]}
        ),
    )
    pytester.makefile(".json", extra=json.dumps({"http": [{"method": "GET", "path": "/x", "json": {}}]}))
    pytester.makepyfile("""
        import boto3, pytest

        pytestmark = pytest.mark.mockkit("used.json")

        def test_ok(mockkit):
            c = boto3.client("dynamodb", region_name="ap-southeast-1")
            assert c.list_tables()["TableNames"] == ["tbl"]

        @pytest.mark.mockkit("extra.json")
        def test_unused_http_stub_fails(mockkit):
            boto3.client("dynamodb", region_name="ap-southeast-1").list_tables()

        @pytest.mark.mockkit("extra.json", strict=False)
        def test_lenient(mockkit):
            boto3.client("dynamodb", region_name="ap-southeast-1").list_tables()
    """)
    r = pytester.runpytest("-p", "no:cacheprovider")
    r.assert_outcomes(passed=3, errors=1)
    r.stdout.fnmatch_lines(["*unused stub extra.json#http[[]0[]]*"])


def test_closest_marker_wins_and_failed_test_is_not_buried(pytester):
    pytester.makefile(".json", mod=json.dumps({"http": [{"method": "GET", "path": "/x", "json": {"from": "module"}}]}))
    pytester.makefile(".json", fn=json.dumps({"http": [{"method": "GET", "path": "/x", "json": {"from": "function"}}]}))
    pytester.makepyfile("""
        import pytest, requests

        pytestmark = pytest.mark.mockkit("mod.json", strict=False)

        @pytest.mark.mockkit("fn.json")
        def test_function_stub_wins(mockkit):
            assert requests.get(mockkit.url + "/x", timeout=5).json() == {"from": "function"}

        def test_fails_for_its_own_reason(mockkit):
            assert 1 == 2
    """)
    r = pytester.runpytest("-p", "no:cacheprovider")
    r.assert_outcomes(passed=1, failed=1)
    r.stdout.no_fnmatch_line("*unused stub*")


def test_record_is_refused_in_ci(pytester, monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("MOCKKIT_ALLOW_RECORD", raising=False)
    pytester.makepyfile("def test_x(mockkit):\n    pass\n")
    r = pytester.runpytest("-p", "no:cacheprovider", "--mockkit-record")
    assert r.ret == pytest.ExitCode.USAGE_ERROR  # 0.6: refused at start, before any conftest can call AWS
    r.stderr.fnmatch_lines(["*refused when CI is set*"])


def test_setup_failure_and_skip_do_not_add_unused_noise(pytester):
    pytester.makefile(".json", s=json.dumps({"http": [{"method": "GET", "path": "/x", "json": {}}]}))
    pytester.makepyfile("""
        import pytest

        pytestmark = pytest.mark.mockkit("s.json")

        @pytest.fixture
        def broken(mockkit):
            raise RuntimeError("setup broke")

        def test_setup_fails(broken):
            pass

        def test_skipped(mockkit):
            pytest.skip("not today")
    """)
    r = pytester.runpytest("-p", "no:cacheprovider")
    r.assert_outcomes(errors=1, skipped=1)
    r.stdout.no_fnmatch_line("*unused stub*")


def test_allow_record_false_does_not_open_the_guard(pytester, monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("MOCKKIT_ALLOW_RECORD", "false")
    pytester.makepyfile("def test_x(mockkit):\n    pass\n")
    assert pytester.runpytest("-p", "no:cacheprovider", "--mockkit-record").ret == pytest.ExitCode.USAGE_ERROR
