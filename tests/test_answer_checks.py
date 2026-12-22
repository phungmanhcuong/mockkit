"""Design B, the checks of an answer when a mock file loads: enum values that only look like a placeholder, enum map
keys, required members when asked for, and bytes inside an event-stream chunk."""

import pytest

from mockkit import AwsMock, MockError

R = "us-east-1"


def S(service, operation, response, **kw):
    return {"service": service, "operation": operation, "response": response, **kw}


# -- enum values and placeholders ------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["bogus{x}", "{", "{mysql_hosts}", "SUCCEEDED{mysql_host}"])
def test_a_brace_does_not_switch_the_enum_check_off(value):
    with pytest.raises(MockError, match="is not one of"):
        AwsMock([S("textract", "GetDocumentAnalysis", {"JobStatus": value})])


def test_mockkits_own_placeholders_still_load():
    endpoint = {"Address": "{mysql_host}", "Port": "{mysql_port}"}
    AwsMock([S("rds", "DescribeDBInstances", {"DBInstances": [{"Endpoint": endpoint}]})])
    AwsMock(
        [
            S("textract", "StartDocumentAnalysis", {"JobId": "j"}, remember={"tag": "JobTag"}),
            S("textract", "GetDocumentAnalysis", {"JobStatus": "${tag}"}),
        ]
    )
