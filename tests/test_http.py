import base64

import httpx
import pytest
import requests
import urllib3
from botocore.credentials import Credentials
from opensearchpy import AWSV4SignerAuth, OpenSearch, RequestsHttpConnection

from mockkit import HttpMock, Kit, MockError


def test_path_template_query_headers_and_json_subset():
    m = HttpMock(
        [
            {
                "method": "POST",
                "path": "/v1/users/{id}/charges",
                "match": {"query": {"dry": "1"}, "headers": {"Idempotency-Key": "k1"}, "json": {"amount": 5}},
                "status": 201,
                "json": {"id": "ch_1"},
            }
        ]
    )
    with m:
        r = requests.post(
            f"{m.url}/v1/users/42/charges?dry=1",
            json={"amount": 5, "currency": "usd"},
            headers={"Idempotency-Key": "k1"},
            timeout=5,
        )
        assert (r.status_code, r.json()) == (201, {"id": "ch_1"})
        r = requests.post(f"{m.url}/v1/users/42/charges?dry=0", json={"amount": 5}, timeout=5)
        assert r.status_code == 501 and r.json()["mockkit"] == "no stub matched"
    assert m.unmatched[0]["query"] == {"dry": "0"}


def test_every_client_library_reaches_it_including_chunked_bodies():
    m = HttpMock(
        [
            {"method": "PUT", "path": "/up", "match": {"body_contains": "part2"}, "text": "ok"},
            {
                "method": "GET",
                "path": "/bin",
                "body_b64": base64.b64encode(b"\x00\x01").decode(),
                "headers": {"Content-Type": "application/octet-stream"},
            },
        ]
    )
    with m:

        def gen():
            yield b"part1-"
            yield b"part2"

        assert httpx.put(f"{m.url}/up", content=gen()).text == "ok"  # Transfer-Encoding: chunked
        assert urllib3.request("GET", f"{m.url}/bin").data == b"\x00\x01"


def test_times_makes_a_retry_sequence():
    m = HttpMock(
        [
            {"method": "GET", "path": "/r", "times": 1, "status": 429, "headers": {"Retry-After": "0"}},
            {"method": "GET", "path": "/r", "json": {"ok": True}},
        ]
    )
    with m:
        codes = [requests.get(f"{m.url}/r", timeout=5).status_code for _ in range(3)]
    assert codes == [429, 200, 200]


def test_delay_produces_a_real_client_timeout():
    m = HttpMock([{"method": "GET", "path": "/slow", "delay": 0.5, "json": {}}])
    with m, pytest.raises(requests.exceptions.ReadTimeout):
        requests.get(f"{m.url}/slow", timeout=0.1)


def test_connection_refused_after_stop():
    m = HttpMock([]).start()
    url = m.url
    m.stop()
    with pytest.raises(requests.exceptions.ConnectionError):
        requests.get(url, timeout=1)


@pytest.mark.parametrize("service, hits", [("es", 1), ("aoss", 0)])
def test_sigv4_service_name_is_checked(service, hits):
    """A managed-domain client signs with `es`; a stub for Serverless (`aoss`) must not match it."""
    m = HttpMock(
        [
            {
                "method": "POST",
                "path": "/orders/_search",
                "match": {"sigv4_service": service},
                "json": {
                    "took": 1,
                    "timed_out": False,
                    "_shards": {"total": 1, "successful": 1, "failed": 0},
                    "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
                },
            }
        ]
    )
    auth = AWSV4SignerAuth(Credentials("AKIDTEST", "secret"), "ap-southeast-1", "es")
    with m:
        host = m.url.split("//")[1]
        client = OpenSearch(
            hosts=[{"host": host.split(":")[0], "port": int(host.split(":")[1])}],
            http_auth=auth,
            use_ssl=False,
            connection_class=RequestsHttpConnection,
            max_retries=0,
        )
        if hits:
            assert client.search(index="orders", body={"query": {"match_all": {}}})["hits"]["total"]["value"] == 0
        else:
            with pytest.raises(Exception, match="501"):
                client.search(index="orders", body={"query": {"match_all": {}}})


def test_kit_fails_on_unused_and_unmatched(write):
    f = write(
        "m.json",
        {"http": [{"method": "GET", "path": "/a", "json": {}}, {"method": "GET", "path": "/never", "json": {}}]},
    )
    kit = Kit(f)
    with pytest.raises(MockError) as e, kit:
        requests.get(f"{kit.url}/a", timeout=5)
        requests.get(f"{kit.url}/b", timeout=5)
    assert "unused stub m.json#http[1]" in str(e.value) and "no stub matched HTTP GET /b" in str(e.value)


def test_response_file_and_merge_patch(write):
    write("base/search.json", {"took": 5, "hits": {"total": {"value": 9, "relation": "eq"}, "hits": []}, "x": 1})
    f = write(
        "m.json",
        {
            "http": [
                {
                    "method": "GET",
                    "path": "/s",
                    "response_file": "base/search.json",
                    "merge": {"hits": {"total": {"value": 1}}, "x": None},
                }
            ]
        },
    )
    with Kit(f) as kit:
        body = requests.get(f"{kit.url}/s", timeout=5).json()
    assert body == {"took": 5, "hits": {"total": {"value": 1, "relation": "eq"}, "hits": []}}


@pytest.mark.parametrize(
    "doc, needle",
    [
        ({"htp": []}, "unknown top-level key"),
        ({"http": [{"method": "GET", "path": "/", "merge": {}}]}, "`merge` needs `response_file`"),
        ("{not json", "mock file"),
    ],
)
def test_bad_mock_files(write, doc, needle):
    with pytest.raises(MockError, match=needle):
        Kit(write("bad.json", doc))
