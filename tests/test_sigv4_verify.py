"""Roadmap 5.5 (design N): SigV4 is verified, not only read. A stub that names `sigv4_service` matches only a request
whose signature mockkit recomputes with the test credentials (the signer under test is opensearch-py's, which uses
botocore's SigV4Auth), and `require_sigv4` makes every unsigned or badly signed request fail."""

import pytest
from botocore.credentials import Credentials
from opensearchpy import AWSV4SignerAuth, OpenSearch, RequestsHttpConnection

from mockkit import HttpMock, Kit, MockError
from mockkit import opensearch as osk
from mockkit.http import sigv4_problem

CREDS = ("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
REGION = "ap-southeast-1"


def client(m, access="AKIDEXAMPLE", secret=CREDS[1], service="aoss"):
    auth = AWSV4SignerAuth(Credentials(access, secret), REGION, service)
    host, port = m.url.split("//")[1].split(":")
    return OpenSearch(
        hosts=[{"host": host, "port": int(port)}],
        http_auth=auth,
        use_ssl=False,
        connection_class=RequestsHttpConnection,
        max_retries=0,
    )


def stubs(service="aoss"):
    return [osk.search_stub("p", osk.search(), sigv4_service=service) | {"times": 5}]


def test_a_request_signed_with_the_test_credentials_matches():
    with HttpMock(stubs(), sigv4_credentials=CREDS) as m:
        assert client(m).search(index="p", body={"query": {"match_all": {}}})["hits"]["hits"] == []


@pytest.mark.parametrize(
    "kw, word",
    [({"secret": "another-secret"}, "signature"), ({"access": "AKIDOTHER"}, "access key")],
    ids=["wrong-secret", "wrong-access-key"],
)
def test_a_request_signed_with_other_credentials_does_not_match_and_says_why(kw, word):
    with HttpMock(stubs(), sigv4_credentials=CREDS) as m:
        with pytest.raises(Exception, match="501|no stub"):
            client(m, **kw).search(index="p", body={})
        assert word in m.why[id(m.unmatched[0])][0]


def test_without_known_credentials_only_the_scope_is_checked():
    with HttpMock(stubs(), sigv4_credentials=None) as m:
        assert client(m, secret="anything").search(index="p", body={})["hits"]["hits"] == []


def test_a_kit_takes_the_credentials_too():
    kit = Kit(settle=0, sigv4_credentials=CREDS)
    kit.load_doc({"http": stubs()})
    with pytest.raises(MockError, match="not the one the test credentials make"):  # the bad call fails the test
        with kit:
            assert client(kit).search(index="p", body={})["hits"]["hits"] == []
            with pytest.raises(Exception, match="501|no stub"):
                client(kit, secret="wrong").search(index="p", body={})


def _signed_request():
    """A request dict as HttpMock builds it, signed by botocore for a body, with the raw parts the check needs."""
    import hashlib
    from datetime import datetime, timezone

    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    body = b'{"query":{"match_all":{}}}'
    request = AWSRequest(
        method="POST",
        url="http://127.0.0.1:9200/p/_search?size=1",
        data=body,
        headers={"x-amz-content-sha256": hashlib.sha256(body).hexdigest()},
    )
    SigV4Auth(Credentials(*CREDS), "aoss", REGION).add_auth(request)
    headers = {k.lower(): v for k, v in request.headers.items()}
    headers["host"] = "127.0.0.1:9200"
    req = {
        "method": "POST",
        "headers": headers,
        "_sig": {"path": "/p/_search", "query": "size=1", "body": body},
    }
    return req, datetime.strptime(headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()


def test_the_check_accepts_a_good_signature_and_names_each_way_it_can_fail():
    req, at = _signed_request()
    assert sigv4_problem(req, CREDS, now=at) is None
    assert "body" in sigv4_problem({**req, "_sig": {**req["_sig"], "body": b"{}"}}, CREDS, now=at)
    bad_path = {**req, "_sig": {**req["_sig"], "path": "/q/_search"}}
    assert "signature" in sigv4_problem(bad_path, CREDS, now=at)
    bad_query = {**req, "_sig": {**req["_sig"], "query": "size=2"}}
    assert "signature" in sigv4_problem(bad_query, CREDS, now=at)
    assert "signature" in sigv4_problem({**req, "method": "GET"}, CREDS, now=at)
    assert "too old" in sigv4_problem(req, CREDS, now=at + 16 * 60)
    assert "in the future" in sigv4_problem(req, CREDS, now=at - 6 * 60)
    assert sigv4_problem(req, CREDS, now=at + 14 * 60) is None
    assert "not signed" in sigv4_problem({**req, "headers": {"host": "x"}}, CREDS, now=at)


def test_require_sigv4_refuses_unsigned_and_wrongly_signed_requests_and_fails_the_test():
    kit = Kit(settle=0, require_sigv4="aoss")
    kit.load_doc({"http": stubs("aoss")})
    with pytest.raises(MockError, match="require_sigv4"):
        with kit:
            host, port = kit.url.split("//")[1].split(":")
            plain = OpenSearch(hosts=[{"host": host, "port": int(port)}], use_ssl=False, max_retries=0)
            with pytest.raises(Exception, match="403"):
                plain.search(index="p", body={})
            with pytest.raises(Exception, match="403"):
                client(kit, service="es").search(index="p", body={})


def test_require_sigv4_lets_a_signed_request_through():
    with HttpMock(stubs("aoss"), require_sigv4="aoss", sigv4_credentials=CREDS) as m:
        assert client(m).search(index="p", body={})["hits"]["hits"] == []
        assert m.contract_violations == []
