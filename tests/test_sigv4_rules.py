"""Design N, defects B2 and B7: `require_sigv4` refuses what AWS refuses. A forged header or presigned URL, an unsigned
host or x-amz-* header, a credential scope of another day. Signers under test are botocore's and opensearch-py's; the
rules are those of the IAM User Guide (reference_sigv-create-signed-request.html,
reference_sigv-troubleshooting.html) and of the S3 developer guide (sigv4-query-string-auth.html)."""

import asyncio
import contextlib
import datetime
import hashlib
import importlib.util
import json
import sys
import time
import types

import boto3
import pytest
import requests
from botocore.auth import S3SigV4QueryAuth, SigV4Auth, SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from opensearchpy import (
    AsyncHttpConnection,
    AsyncOpenSearch,
    AWSV4SignerAsyncAuth,
    AWSV4SignerAuth,
    OpenSearch,
    RequestsHttpConnection,
    Urllib3AWSV4SignerAuth,
    Urllib3HttpConnection,
)

from mockkit import HttpMock, Kit, MockError
from mockkit import opensearch as osk
from mockkit.rds import iam_token_problem

CREDS = ("AKIDEXAMPLE", "test/Secret+key")
REGION = "ap-southeast-1"
UTC = datetime.timezone.utc


def anything(service="es"):
    """A server where every signed GET, POST and PUT is answered, so a refusal comes from the signature check."""
    stubs = [osk.stub(m, p, osk.search()) for m in ("GET", "POST", "PUT") for p in ("/{a}", "/{a}/{b}", "/{a}/{b}/{c}")]
    return HttpMock(stubs, require_sigv4=service, sigv4_credentials=CREDS)


def signed(url, service="es", method="GET", body=b"", headers=None, creds=CREDS, signer=SigV4Auth, **kw):
    """The request botocore's signer makes."""
    request = AWSRequest(method=method, url=url, data=body, headers=headers or {})
    signer(Credentials(*creds), service, REGION, **kw).add_auth(request)
    return request


def hand_signed(m, names, day=None, extra=None, path="/p/_search"):
    """Headers signed by hand over exactly `names`: a signature that is right but covers too little."""
    import hmac

    stamp = datetime.datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    day = day or stamp[:8]
    heads = {"host": m.url.split("//")[1], "x-amz-date": stamp, **(extra or {})}
    canon = "".join(f"{n}:{heads[n]}\n" for n in names)
    text = "\n".join(["GET", path, "", canon, ";".join(names), hashlib.sha256(b"").hexdigest()])
    scope = f"{day}/{REGION}/es/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(text.encode()).hexdigest()])
    key = ("AWS4" + CREDS[1]).encode()
    for part in (day, REGION, "es", "aws4_request", to_sign):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    auth = f"AWS4-HMAC-SHA256 Credential={CREDS[0]}/{scope}, SignedHeaders={';'.join(names)}, Signature={key.hex()}"
    return {**heads, "authorization": auth}


def refusal(m, answer):
    assert answer.status_code == 403, answer.text
    assert len(m.contract_violations) == 1  # and so the test fails at the end of a Kit
    return answer.json()["message"]


# --- B2: only a well-formed header or a verified URL counts ------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        "Bearer x Credential=AKIDEXAMPLE/{day}/eu-west-1/es/aws4_request",
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/{day}/eu-west-1/es/aws4_request",
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/{day}/eu-west-1/es/aws4_request, SignedHeaders=host, Signature=00",
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/{day}/eu-west-1/es/aws4_request, SignedHeaders=host, Signature",
        "AWS4-ECDSA-P256-SHA256 Credential=AKIDEXAMPLE/{day}/es/aws4_request, SignedHeaders=host, Signature=00",
    ],
    ids=["bearer", "no-signature", "short-signature", "no-equal-sign", "sigv4a"],
)
@pytest.mark.parametrize("creds", [CREDS, None], ids=["credentials", "no-credentials"])
def test_a_header_that_is_not_a_whole_sigv4_header_is_refused(header, creds):
    header = header.format(day=time.strftime("%Y%m%d", time.gmtime()))
    m = HttpMock([osk.stub("GET", "/p", {})], require_sigv4="es", sigv4_credentials=creds)
    with m:
        text = refusal(m, requests.get(f"{m.url}/p", headers={"Authorization": header}, timeout=5))
    assert "AKIDEXAMPLE" not in text  # a header may hold a real token: never quoted


def test_a_bearer_header_with_a_credential_in_it_matches_no_sigv4_stub():
    forged = "Bearer x Credential=AKIDEXAMPLE/20261221/ap-southeast-1/es/aws4_request"
    for creds in (CREDS, None):
        with HttpMock([osk.stub("GET", "/p", {}, sigv4_service="es")], sigv4_credentials=creds) as m:
            assert requests.get(f"{m.url}/p", headers={"Authorization": forged}, timeout=5).status_code == 501
            assert "request has None" in m.why[id(m.unmatched[0])][0]


def test_an_unsigned_request_is_refused():
    with anything() as m:
        assert "not signed" in refusal(m, requests.get(f"{m.url}/p", timeout=5))


# --- presigned URLs ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("service, signer", [("es", SigV4QueryAuth), ("s3", S3SigV4QueryAuth)])
def test_a_presigned_url_passes_and_an_edited_or_forged_one_does_not(service, signer):
    with anything(service) as m:
        url = signed(f"{m.url}/p/a%20b?size=1&q=x%20y", service, signer=signer, expires=60).url
        assert requests.get(url, timeout=5).status_code == 200
        assert m.contract_violations == []
        for old, new, why in [
            ("size=1", "size=2", "signature is not the one"),
            ("/p/a%20b", "/p/other", "signature is not the one"),
            ("X-Amz-Expires=60", "X-Amz-Expires=61", "signature is not the one"),
            ("AKIDEXAMPLE", "AKIDOTHER", "access key is 'AKIDOTHER'"),
            ("X-Amz-Expires=60", "X-Amz-Expires=604801", "must be 1 to 604800 seconds, got '604801'"),
            ("X-Amz-Expires=60", "X-Amz-Expires=0", "must be 1 to 604800 seconds, got '0'"),
            ("X-Amz-SignedHeaders=host", "X-Amz-SignedHeaders=", "has no SignedHeaders"),
            ("X-Amz-SignedHeaders=host", "X-Amz-SignedHeaders=range", "host header is not signed"),
        ]:
            assert old in url
            m.contract_violations.clear()
            assert why in refusal(m, requests.get(url.replace(old, new), timeout=5)), new
        m.contract_violations.clear()
        assert "has no Signature" in refusal(m, requests.get(url.split("&X-Amz-Signature=")[0], timeout=5))


def test_a_forged_presigned_url_is_refused_with_and_without_credentials():
    query = {"X-Amz-Credential": f"AKIDEXAMPLE/20200101/{REGION}/es/aws4_request", "X-Amz-Signature": "00"}
    for creds in (CREDS, None):
        with HttpMock([osk.stub("GET", "/p", {})], require_sigv4="es", sigv4_credentials=creds) as m:
            assert "has no Algorithm" in refusal(m, requests.get(f"{m.url}/p", params=query, timeout=5))


def test_a_url_with_two_credentials_is_refused():
    with anything() as m:
        url = signed(f"{m.url}/p?X-Amz-Credential=AKIDEXAMPLE/20200101/x/aoss/aws4_request", signer=SigV4QueryAuth).url
        twice = url.replace("X-Amz-Date", f"X-Amz-Credential={CREDS[0]}/20200101/x/aoss/aws4_request&X-Amz-Date")
        refusal(m, requests.get(twice, timeout=5))


def test_a_presigned_url_of_another_secret_matches_no_sigv4_stub_and_says_why():
    with HttpMock([osk.stub("GET", "/p", {}, sigv4_service="es")], sigv4_credentials=CREDS) as m:
        url = signed(f"{m.url}/p", creds=("AKIDEXAMPLE", "other"), signer=SigV4QueryAuth).url
        assert requests.get(url, timeout=5).status_code == 501
        assert "signature is not the one" in m.why[id(m.unmatched[0])][0]


def test_a_presigned_url_expires_when_the_clock_passes_its_time():
    kit = Kit(settle=0, sigv4_credentials=CREDS)
    kit.load_doc({"http": [{"path": "/p", "match": {"sigv4_service": "es"}, "json": {}}]})
    with pytest.raises(MockError, match=r"the presigned URL expired \d+ s ago \(X-Amz-Expires=3600\)"), kit:
        url = signed(f"{kit.url}/p", signer=SigV4QueryAuth, expires=3600).url
        assert requests.get(url, timeout=5).status_code == 200
        kit.clock.advance(minutes=59)  # an advanced clock is that much later than now
        assert requests.get(url, timeout=5).status_code == 200
        kit.clock.advance(minutes=2)
        assert requests.get(url, timeout=5).status_code == 501


@pytest.fixture(params=["advance", "frozen"])
def frozen(request, monkeypatch):
    """The two ways to use the clock. time-machine and freezegun are not dependencies: without them a stand-in moves
    the times botocore and mockkit read."""
    if request.param == "advance":
        return lambda clock: contextlib.nullcontext()
    if not any(map(importlib.util.find_spec, ("time_machine", "freezegun"))):

        class Frozen:
            def __init__(self, at, tick=False):
                self.at, self.patch = at, pytest.MonkeyPatch()

            def move_to(self, at):
                self.at = at

            def start(self):
                self.patch.setattr(time, "time", lambda: self.at.timestamp())
                self.patch.setattr("botocore.auth.get_current_datetime", lambda *a, **k: self.at.replace(tzinfo=None))
                return self

            def stop(self):
                self.patch.undo()

        module = types.ModuleType("time_machine")
        module.travel = Frozen
        monkeypatch.setitem(sys.modules, "time_machine", module)
    return lambda clock: clock.frozen()


def both(url):
    """The same request signed in the header and as a presigned URL of 15 minutes: [(url, headers)]."""
    header, query = signed(url), signed(url, signer=SigV4QueryAuth, expires=900)
    return [(header.url, dict(header.headers)), (query.url, {})]


def answers(requests_):
    return [requests.get(url, headers=heads, timeout=5).status_code for url, heads in requests_]


@pytest.mark.parametrize(
    "start", [None, datetime.datetime(2026, 1, 15, tzinfo=UTC), datetime.datetime(2031, 1, 1, tzinfo=UTC)]
)
def test_a_request_signed_after_the_clock_moved_is_fresh_and_an_older_one_ages(frozen, start):
    kit = Kit(settle=0, sigv4_credentials=CREDS, require_sigv4="es")
    kit.load_doc({"http": [{"path": "/p", "json": {}}]})
    with kit:
        url = f"{kit.url}/p"
        if start:
            kit.clock.set(start)  # chooses the date: nothing is older or newer for it
        with frozen(kit.clock):
            old = both(url)
            assert answers(old) == [200, 200]
            kit.clock.advance(minutes=14)
            assert answers(old + both(url)) == [200] * 4
            kit.clock.advance(minutes=2)
            assert answers(old) == [403, 403]
            assert answers(both(url)) == [200, 200]
        assert [v.split("refused it: ")[1].split(" (")[0][:26] for v in kit.http.contract_violations] == [
            "the signature is too old",
            "the presigned URL expired ",
        ]
        kit.http.contract_violations.clear()


@pytest.mark.parametrize("minutes, status", [(14, 200), (16, 403)])
@pytest.mark.parametrize("signed_inside", [True, False])
@pytest.mark.parametrize("frozen", ["frozen"], indirect=True)
def test_a_request_may_be_signed_on_one_side_of_frozen_and_sent_on_the_other(frozen, signed_inside, minutes, status):
    kit = Kit(settle=0, sigv4_credentials=CREDS, require_sigv4="es")
    kit.load_doc({"http": [{"path": "/p", "json": {}, "lenient": True}]})
    with kit:
        old = [] if signed_inside else both(f"{kit.url}/p")
        with frozen(kit.clock):
            old = old or both(f"{kit.url}/p")
            kit.clock.advance(minutes=minutes)
            if not signed_inside:
                assert answers(old) == [status] * 2
        assert answers(old) == [status] * 2
        kit.http.contract_violations.clear()


def test_an_opensearch_client_and_an_iam_token_follow_the_same_clock():
    kit = Kit(settle=0, sigv4_credentials=CREDS, require_sigv4="es")
    kit.load_doc({"http": [osk.search_stub("p", osk.search())]})
    with kit:
        kit.clock.advance(hours=20)
        client(kit, "es", AWSV4SignerAuth, RequestsHttpConnection).search(index="p", body={})
        token = boto3.client("rds", region_name=REGION).generate_db_auth_token("db", 3306, "app")
        assert iam_token_problem(token, "app", {}, kit.clock.moments()) is None  # not moved on twice


def test_the_signers_clock_is_left_alone_without_the_check_and_after_the_test():
    import botocore.auth

    before = botocore.auth.get_current_datetime
    with Kit(settle=0) as kit:
        assert kit.url
        kit.clock.advance(days=3)
        assert signed(f"{kit.url}/p").headers["X-Amz-Date"][:8] == datetime.datetime.now(UTC).strftime("%Y%m%d")
    assert botocore.auth.get_current_datetime is before


# --- Signature Version 2 -----------------------------------------------------------------------------------------


def test_a_version_2_signature_is_named_with_the_way_out():
    """boto3 presigns S3 URLs with Signature Version 2 in us-east-1 unless the client asks for s3v4."""
    with anything("s3") as m:
        keys = {"aws_access_key_id": CREDS[0], "aws_secret_access_key": CREDS[1]}
        s3 = boto3.client(
            "s3", endpoint_url=m.url, region_name="us-east-1", config=Config(signature_version="s3"), **keys
        )
        url = s3.generate_presigned_url("get_object", Params={"Bucket": "b", "Key": "k"})
        for heads, target in (({}, url), ({"Authorization": f"AWS {CREDS[0]}:c2lnbmF0dXJl"}, f"{m.url}/b/k")):
            m.contract_violations.clear()
            text = refusal(m, requests.get(target, headers=heads, timeout=5))
            assert "Signature Version 2" in text and "signature_version='s3v4'" in text
            assert CREDS[0] not in text


def test_boto3_presigned_urls_for_s3_get_and_put():
    with anything("s3") as m:
        s3 = boto3.client(
            "s3",
            endpoint_url=m.url,
            region_name=REGION,
            aws_access_key_id=CREDS[0],
            aws_secret_access_key=CREDS[1],
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        params = {"Bucket": "b", "Key": "in/a b+c=(1).txt"}
        get = s3.generate_presigned_url(
            "get_object", Params={"Bucket": "b", "Key": "a b+c=(1)~é.txt"}, ExpiresIn=604800
        )
        assert requests.get(get, timeout=5).status_code == 200
        put = s3.generate_presigned_url("put_object", Params={**params, "ContentType": "text/csv"}, ExpiresIn=60)
        body = {"data": b"any payload", "timeout": 5}  # UNSIGNED-PAYLOAD: the URL does not know the body
        assert requests.put(put, headers={"Content-Type": "text/csv"}, **body).status_code == 200
        assert m.contract_violations == []
        assert "signature is not the one" in refusal(m, requests.put(put, headers={"Content-Type": "a/b"}, **body))
        m.contract_violations.clear()
        text = refusal(m, requests.put(put, **body))
        assert "signed header content-type was not sent" in text


# --- B7: what must be signed -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "names, extra, day, why",
    [
        (["host", "x-amz-date"], None, None, None),
        (["x-amz-date"], None, None, "host header is not signed"),
        (["host"], None, None, "header x-amz-date was sent but is not signed"),
        (["host", "x-amz-date"], {"x-amz-target": "a.b"}, None, "header x-amz-target was sent but is not signed"),
        (["host", "x-amz-date"], {"x-amz-security-token": "t"}, None, "x-amz-security-token was sent but is not"),
        (["host", "x-amz-date"], None, "20200101", "credential scope (20200101) is not the day of the request"),
        (["x-amz-date", "host"], None, None, "alphabetical order"),
    ],
    ids=["good", "no-host", "no-date", "x-amz-target", "token", "other-day", "order"],
)
def test_host_and_x_amz_headers_must_be_signed_for_the_day_of_the_request(names, extra, day, why):
    with anything() as m:
        answer = requests.get(f"{m.url}/p/_search", headers=hand_signed(m, names, day, extra), timeout=5)
        if why is None:
            assert answer.status_code == 200, answer.text
        else:
            assert why in refusal(m, answer)


def test_a_date_header_instead_of_x_amz_date():
    with anything() as m:
        heads = dict(signed(f"{m.url}/p", headers={"Date": "x"}).headers)
        assert "X-Amz-Date" not in heads and heads["Date"].endswith("-0000")
        assert requests.get(f"{m.url}/p", headers=heads, timeout=5).status_code == 200
        assert "date AWS can read" in refusal(m, requests.get(f"{m.url}/p", headers={**heads, "Date": "?"}, timeout=5))


def test_temporary_credentials_need_their_session_token():
    three = (*CREDS, "session/token==")
    with HttpMock([osk.stub("GET", "/p", {})], require_sigv4="es", sigv4_credentials=three) as m:
        for url_or_heads in (SigV4Auth, SigV4QueryAuth):
            good, bare = (signed(f"{m.url}/p", creds=c, signer=url_or_heads) for c in (three, CREDS))
            assert requests.get(good.url, headers=dict(good.headers), timeout=5).status_code == 200
            m.contract_violations.clear()
            assert "no session token" in refusal(m, requests.get(bare.url, headers=dict(bare.headers), timeout=5))


def test_serverless_wants_the_content_hash_header_signed():
    """serverless-clients.html#serverless-signing and serverless-troubleshooting.html."""
    with anything("aoss") as m:
        plain = signed(f"{m.url}/p", "aoss")
        assert "x-amz-content-sha256 header is missing" in refusal(
            m, requests.get(f"{m.url}/p", headers=dict(plain.headers), timeout=5)
        )
        for value, why in (
            (hashlib.sha256(b"").hexdigest(), "is not signed"),
            ("UNSIGNED-PAYLOAD", "wants the SHA-256"),
        ):
            m.contract_violations.clear()
            given = {"x-amz-content-sha256": value}
            heads = plain.headers if why == "is not signed" else signed(f"{m.url}/p", "aoss", headers=given).headers
            assert why in refusal(m, requests.get(f"{m.url}/p", headers={**heads, **given}, timeout=5))


# --- normal clients pass -----------------------------------------------------------------------------------------


def client(m, service, auth, connection, **kw):
    host, port = m.url.split("//")[1].split(":")
    given = {"http_auth": auth(Credentials(*CREDS), REGION, service), "connection_class": connection, "max_retries": 0}
    return (AsyncOpenSearch if connection is AsyncHttpConnection else OpenSearch)(
        hosts=[{"host": host, "port": int(port)}], **given, **kw
    )


@pytest.mark.parametrize("service", ["es", "aoss"])
@pytest.mark.parametrize(
    "auth, connection",
    [(AWSV4SignerAuth, RequestsHttpConnection), (Urllib3AWSV4SignerAuth, Urllib3HttpConnection)],
    ids=["requests", "urllib3"],
)
def test_opensearch_py_signers_pass(service, auth, connection):
    with anything(service) as m:
        client(m, service, auth, connection).search(index="p,q*", body={"a": 1}, q="name:a b+c", size=2)
        client(m, service, auth, connection, http_compress=True).search(index="p", body={"a": 1})  # signs the gzip
        client(m, service, auth, connection).get(index="p", id="a b+:@*~ü")
        assert m.contract_violations == []


@pytest.mark.filterwarnings("ignore:enable_cleanup_closed:DeprecationWarning")
@pytest.mark.parametrize("service", ["es", "aoss"])
def test_the_async_signer_passes(service):
    async def run(m):
        c = client(m, service, AWSV4SignerAsyncAuth, AsyncHttpConnection)
        try:
            await c.search(index="p", body={"a": 1}, q="a b", size=1)
        finally:
            await c.close()

    with anything(service) as m:
        asyncio.run(run(m))
        assert m.contract_violations == []


def test_a_domain_takes_the_content_hash_header_unsigned():
    """opensearch-py before 3.2 adds x-amz-content-sha256 after signing, and is in wide use against domains."""
    with anything("es") as m:
        heads = dict(signed(f"{m.url}/p").headers) | {"X-Amz-Content-SHA256": hashlib.sha256(b"").hexdigest()}
        assert requests.get(f"{m.url}/p", headers=heads, timeout=5).status_code == 200


def test_a_path_is_normalised_and_encoded_twice_except_for_s3():
    with anything("es") as m, anything("s3") as s3:
        for server, service in ((m, "es"), (s3, "s3")):
            url = f"{server.url}/p/a%2Fb%20c"
            signer = {"es": SigV4Auth, "s3": S3SigV4QueryAuth}[service]
            r = signed(url, service, signer=signer)
            assert requests.get(r.url, headers=dict(r.headers), timeout=5).status_code != 403
            assert server.contract_violations == []


def test_boto3_streams_an_s3_object_in_chunks(tmp_path):
    """Over HTTPS botocore sends the body in chunks with x-amz-content-sha256: STREAMING-UNSIGNED-PAYLOAD-TRAILER."""
    stub = {"method": "PUT", "path": "/b/k", "text": "", "headers": {"ETag": '"x"'}}
    with HttpMock([stub], tls=True, require_sigv4="s3", sigv4_credentials=CREDS) as m:
        s3 = boto3.client(
            "s3",
            endpoint_url=m.url,
            region_name=REGION,
            aws_access_key_id=CREDS[0],
            aws_secret_access_key=CREDS[1],
            verify=m.ca_cert,
            config=Config(s3={"addressing_style": "path"}),
        )
        (tmp_path / "f").write_bytes(b"x" * 100)
        with open(tmp_path / "f", "rb") as f:
            s3.put_object(Bucket="b", Key="k", Body=f)
        assert m.calls[0]["headers"]["x-amz-content-sha256"] == "STREAMING-UNSIGNED-PAYLOAD-TRAILER"
        assert m.contract_violations == []


# --- the switch in the mock file and on the marker ---------------------------------------------------------------

FILE = {
    "require_sigv4": "es",
    "sigv4_credentials": {"access_key": CREDS[0], "secret_key": CREDS[1]},
    "http": [{"path": "/p", "json": {}}],
}


def test_a_mock_file_switches_the_check_on(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps(FILE))
    kit = Kit("a.json", base=tmp_path, settle=0)
    with pytest.raises(MockError, match="require_sigv4='es' refused it: the request is not signed"), kit:
        assert requests.get(f"{kit.url}/p", headers=dict(signed(f"{kit.url}/p").headers), timeout=5).status_code == 200
        assert requests.get(f"{kit.url}/p", timeout=5).status_code == 403


@pytest.mark.parametrize(
    "change, why",
    [
        ({"require_sigv4": True}, "`require_sigv4` is a service signing name"),
        ({"sigv4_credentials": {"access_key": "A"}}, "needs access_key and secret_key"),
        ({"sigv4_credentials": {"access_key": "A", "secret_key": "B", "token": "C"}}, "needs access_key"),
    ],
)
def test_a_wrong_setting_fails_at_load(change, why):
    with pytest.raises(MockError, match=why):
        Kit().load_doc({**FILE, **change})


def test_two_files_must_agree_and_an_argument_wins(tmp_path):
    for name, doc in {"a": FILE, "b": FILE, "c": {"require_sigv4": "aoss", "http": [{"path": "/x"}]}}.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(doc))
    kit = Kit("a.json", "b.json", base=tmp_path, settle=0)
    with pytest.raises(MockError, match="c.json: `require_sigv4` differs from the one in a.json"):
        kit.load("c.json")
    assert len(kit.http.entries) == 2 and kit.http.require_sigv4 == "es"  # nothing of c.json is left
    other = Kit("a.json", base=tmp_path, settle=0, require_sigv4="aoss")
    assert other.http.require_sigv4 == "aoss" and other.http.sigv4_credentials == CREDS


@pytest.mark.mockkit(require_sigv4="es", sigv4_credentials=CREDS)
def test_the_marker_takes_the_switch(mockkit):
    mockkit.load_doc({"http": [{"path": "/p", "json": {}}]})
    assert requests.get(f"{mockkit.url}/p", headers=dict(signed(f"{mockkit.url}/p").headers), timeout=5).ok
    assert requests.get(f"{mockkit.url}/p", timeout=5).status_code == 403
    assert len(mockkit.http.contract_violations) == 1
    mockkit.http.contract_violations.clear()  # refused on purpose
