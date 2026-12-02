"""The pytest plugin as users see it: marker, fixture, strict teardown."""

import json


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
