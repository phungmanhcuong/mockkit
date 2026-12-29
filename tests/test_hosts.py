"""`hosts=`: addresses written into the code lead to mockkit, and only while the test runs."""

import os
import socket
import urllib.error
import urllib.request

import httpx
import pymysql
import pytest
import requests
import urllib3

from mockkit import Kit, MockError

pytestmark = pytest.mark.usefixtures("weak_stubs")  # the stubs here are weak on purpose

PAY = {"method": "POST", "path": "/v1/charges", "status": 201, "json": {"id": "ch-1"}}
OK = {"path": "/ok", "json": {"ok": True}}


def clients():
    return {
        "requests": lambda url: requests.get(url, timeout=5).json(),
        "session": lambda url: requests.Session().get(url, timeout=5).json(),
        "httpx": lambda url: httpx.get(url, timeout=5).json(),
        "urllib3": lambda url: urllib3.PoolManager().request("GET", url, retries=False).json(),
        "urllib": lambda url: __import__("json").loads(urllib.request.urlopen(url, timeout=5).read()),
    }


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("client", sorted(clients()))
def test_every_client_reaches_mockkit_and_checks_the_certificate(client, scheme):
    url = f"{scheme}://pay.example.com"
    for _ in range(2):  # a second test has another server and another CA
        with Kit(settle=0, hosts=[url]) as kit:
            kit.load_doc({"http": [OK]})
            assert clients()[client](f"{url}/ok") == {"ok": True}
            assert [c.target for c in kit.calls] == ["GET /ok"]


def test_a_port_in_the_address():
    with Kit(settle=0, hosts=["http://old.example.com:8080"]) as kit:
        kit.load_doc({"http": [OK]})
        assert requests.get("http://old.example.com:8080/ok", timeout=5).json() == {"ok": True}
        with pytest.raises(MockError, match="calls old.example.com on port 80, but hosts= names"):
            requests.get("http://old.example.com/ok", timeout=5)


def test_two_companies_with_the_same_path():
    with Kit(settle=0, hosts=["http://a.example.com", "http://b.example.com"]) as kit:
        stubs = [{**OK, "match": {"headers": {"host": f"{n}.example.com"}}, "json": n} for n in "ab"]
        kit.load_doc({"http": stubs})
        assert [requests.get(f"http://{n}.example.com/ok", timeout=5).json() for n in "ba"] == ["b", "a"]


def test_a_call_without_a_stub_fails_the_test():
    with pytest.raises(MockError, match="no stub matched HTTP GET /ok"):
        with Kit(settle=0, hosts=["http://a.example.com"]):
            assert requests.get("http://a.example.com/ok", timeout=5).status_code == 501


def test_other_names_are_looked_up_as_before():
    with Kit(settle=0, hosts=["http://a.example.com"]):
        assert socket.getaddrinfo("127.0.0.1", 81)[0][4][:2] == ("127.0.0.1", 81)


def test_everything_is_put_back(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "intern")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    opener = urllib.request.build_opener(urllib.request.HTTPBasicAuthHandler())
    monkeypatch.setattr(urllib.request, "_opener", opener)
    before = socket.getaddrinfo
    with Kit(settle=0, hosts=["https://a.example.com"]):
        assert os.environ["NO_PROXY"] == "intern,a.example.com"
        assert os.path.exists(os.environ["SSL_CERT_FILE"])
        assert urllib.request._opener is opener  # one the code made itself is left alone
    assert socket.getaddrinfo is before
    assert os.environ["NO_PROXY"] == "intern" and "SSL_CERT_FILE" not in os.environ


def test_a_failed_start_puts_everything_back():
    before = socket.getaddrinfo
    with pytest.raises(MockError):
        with Kit(settle=0, hosts=["http://a.example.com"], env={"X": "{queue.none}"}):
            pass
    assert socket.getaddrinfo is before


def test_a_database():
    with Kit(settle=0, hosts=["mysql://db.shop.internal", "https://a.example.com"]) as kit:
        kit.load_doc({"mysql": [{"sql": "SELECT 7 AS n", "columns": ["n"], "rows": [["7"]]}]})
        with pymysql.connect(host="db.shop.internal", user="u", password="p") as db:
            with db.cursor() as cursor:
                cursor.execute("SELECT 7 AS n")
                assert cursor.fetchall() == (("7",),)


@pytest.mark.parametrize(
    "hosts, said",
    [
        ("https://a.example.com", "takes a list"),
        ([1], "takes a list"),
        (["a.example.com"], "scheme and name only"),
        (["https://a.example.com/v1"], "scheme and name only"),
        (["ftp://a.example.com"], "scheme and name only"),
        (["http://a.example.com:x"], "scheme and name only"),
        (["https://a.example.com", "http://b.example.com"], "http and https"),
        (["http://a.example.com", "http://a.example.com:81"], "there twice"),
    ],
)
def test_a_mistake(hosts, said):
    with pytest.raises(MockError, match=said):
        Kit(hosts=hosts)


APP = """
import requests

def pay(cents):
    return requests.post("https://pay.example.com/v1/charges", json={"cents": cents}, timeout=5).status_code
"""


def test_on_the_marker_with_fill(pytester):
    """Untested code with a fixed address: the first run writes down what it asks."""
    pytester.makepyfile(app=APP)
    pytester.makepyfile(
        """
        import app, pytest

        pytestmark = pytest.mark.mockkit(hosts=["https://pay.example.com"])

        @pytest.mark.mockkit("mocks/pay.json")
        def test_pay():
            assert app.pay(100) == 201
        """
    )
    pytester.runpytest_subprocess("--mockkit-fill").assert_outcomes(failed=1)
    file = pytester.path / "mocks/pay.json"
    text = file.read_text()
    assert '"/v1/charges"' in text and '"cents": 100' in text
    file.write_text(__import__("json").dumps({"http": [PAY]}))
    pytester.runpytest_subprocess().assert_outcomes(passed=1)
