"""OpenSearch over every protocol mockkit can serve: REST JSON, NDJSON, SigV4, plugins (SQL, PPL), errors,
async clients and the AWS control plane (managed domains, Serverless, Ingestion)."""

import asyncio

import boto3
import pytest
import requests
from botocore.credentials import Credentials
from opensearchpy import (
    AsyncOpenSearch,
    AWSV4SignerAuth,
    ConflictError,
    NotFoundError,
    OpenSearch,
    RequestsHttpConnection,
    TransportError,
    helpers,
)

from mockkit import AwsMock, HttpMock, Kit, MockError
from mockkit import opensearch as osk


def client(m: HttpMock, **kw) -> OpenSearch:
    host, port = m.url.split("//")[1].split(":")
    return OpenSearch(hosts=[{"host": host, "port": int(port)}], use_ssl=False, **kw)


# --- REST JSON ----------------------------------------------------------------------------------------------------


def test_search_with_hits_and_aggregations():
    body = osk.search(
        [osk.hit("products", "1", {"name": "Kettle", "brand": "a"}, 1.5)],
        total=42,
        aggregations={"brands": {"buckets": [{"key": "a", "doc_count": 40}]}},
    )
    with HttpMock([osk.search_stub("products", body, json={"query": {"match": {"name": "kettle"}}})]) as m:
        r = client(m).search(index="products", body={"query": {"match": {"name": "kettle"}}})
    assert r["hits"]["total"] == {"value": 42, "relation": "eq"}
    assert r["hits"]["max_score"] == 1.5
    assert r["aggregations"]["brands"]["buckets"][0]["doc_count"] == 40


def test_search_that_asks_something_else_is_not_answered():
    with HttpMock([osk.search_stub("products", osk.search(), json={"query": {"match": {"name": "kettle"}}})]) as m:
        with pytest.raises(Exception, match="501|no stub"):
            client(m, max_retries=0).search(index="products", body={"query": {"match": {"name": "mug"}}})
        assert m.unmatched
        assert "match.json" in next(iter(m.why.values()))[0]


def test_document_crud_and_head():
    with HttpMock(
        [
            osk.stub("PUT", "/products/_doc/1", osk.written("products", "1"), 201),
            osk.stub("GET", "/products/_doc/1", osk.doc("products", "1", {"name": "Kettle"})),
            osk.stub("HEAD", "/products", status=200),
            osk.stub("HEAD", "/missing", status=404),
            osk.stub("DELETE", "/products/_doc/1", osk.written("products", "1", "deleted", 2)),
            osk.stub("POST", "/products/_count", osk.count(7)),
            osk.stub("GET", "/", osk.info()),
            osk.stub("GET", "/_cluster/health", osk.cluster_health("yellow")),
        ]
    ) as m:
        c = client(m)
        assert c.index(index="products", id="1", body={"name": "Kettle"})["result"] == "created"
        assert c.get(index="products", id="1")["_source"] == {"name": "Kettle"}
        assert c.indices.exists(index="products") is True
        assert c.indices.exists(index="missing") is False
        assert c.delete(index="products", id="1")["result"] == "deleted"
        assert c.count(index="products")["count"] == 7
        assert c.info()["version"]["distribution"] == "opensearch"
        assert c.cluster.health()["status"] == "yellow"


def test_errors_reach_the_client_as_its_own_exceptions():
    with HttpMock(
        [
            osk.error_stub("GET", "/nope/_doc/1", osk.index_not_found("nope")),
            osk.error_stub("PUT", "/products/_create/1", osk.version_conflict("products", "1")),
        ]
    ) as m:
        c = client(m)
        with pytest.raises(NotFoundError) as nf:
            c.get(index="nope", id="1")
        assert nf.value.info["error"]["type"] == "index_not_found_exception"
        with pytest.raises(ConflictError):
            c.create(index="products", id="1", body={})


def test_429_is_retried_then_succeeds():
    stubs = [
        osk.error_stub("POST", "/products/_search", osk.rejected(), json={}) | {"times": 1},
        osk.search_stub("products", osk.search([osk.hit("products", "1", {})])),
    ]
    with HttpMock(stubs) as m:
        r = client(m, max_retries=2, retry_on_status=(429,)).search(index="products", body={})
    assert len(m.calls) == 2 and r["hits"]["total"]["value"] == 1


def test_a_default_opensearch_py_client_does_not_retry_429():
    """opensearch-py retries 502, 503 and 504 by default (`retry_on_status`); a 429 reaches the code at once."""
    stubs = [
        osk.error_stub("POST", "/products/_search", osk.rejected(), json={}) | {"times": 1},
        osk.search_stub("products", osk.search([osk.hit("products", "1", {})])),
    ]
    with HttpMock(stubs) as m:
        with pytest.raises(TransportError) as e:
            client(m, max_retries=2).search(index="products", body={})
    assert e.value.status_code == 429 and len(m.calls) == 1


# --- NDJSON: _bulk and _msearch ---------------------------------------------------------------------------------


def test_bulk_matches_the_lines_of_the_body_and_survives_gzip():
    stub = osk.bulk_stub(
        osk.bulk(osk.bulk_item("index", "products", "kettle"), osk.bulk_item("index", "products", "mug")),
        ndjson=[
            {"index": {"_index": "products", "_id": "kettle"}},
            {"name": "Kettle"},
            {"index": {"_index": "products", "_id": "mug"}},
            {"name": "Mug"},
        ],
    )
    with HttpMock([stub]) as m:
        actions = [
            {"_index": "products", "_id": "kettle", "_source": {"name": "Kettle"}},
            {"_index": "products", "_id": "mug", "_source": {"name": "Mug"}},
        ]
        ok, errors = helpers.bulk(client(m, http_compress=True), actions)
    assert (ok, errors) == (2, [])


def test_bulk_with_a_wrong_line_names_the_line():
    stub = osk.bulk_stub(osk.bulk(), ndjson=[{"index": {"_id": "kettle"}}, {"name": "Kettle"}])
    with HttpMock([stub]) as m:
        with pytest.raises(Exception, match="501|no stub"):
            client(m, max_retries=0).bulk(body=[{"index": {"_id": "kettle"}}, {"name": "Mug"}])
        assert "match.ndjson" in m.why[id(m.unmatched[0])][0]


def test_bulk_item_errors_set_errors_true():
    body = osk.bulk(
        osk.bulk_item("index", "p", "1"),
        osk.bulk_item("create", "p", "2", error=osk.version_conflict("p", "2")),
    )
    assert body["errors"] is True and body["items"][1]["create"]["status"] == 409
    with HttpMock([osk.bulk_stub(body)]) as m:
        ok, errs = helpers.bulk(
            client(m), [{"_index": "p", "_id": "1"}, {"_index": "p", "_id": "2"}], raise_on_error=False
        )
    assert ok == 1 and len(errs) == 1


def test_msearch_answers_each_search_and_one_may_fail():
    body = osk.msearch(osk.search([osk.hit("a", "1", {})]), osk.index_not_found("b"))
    with HttpMock(
        [osk.stub("POST", "/_msearch", body, ndjson=[{"index": "a"}, {"query": {"match_all": {}}}, {"index": "b"}, {}])]
    ) as m:
        r = client(m).msearch(body=[{"index": "a"}, {"query": {"match_all": {}}}, {"index": "b"}, {}])
    assert [x["status"] for x in r["responses"]] == [200, 404]


def test_a_single_json_body_is_not_ndjson():
    with HttpMock([osk.stub("POST", "/x", {"ok": 1}, json={"a": 1})]) as m:
        client(m).transport.perform_request("POST", "/x", body={"a": 1})
    assert m.calls[0]["ndjson"] is None and m.calls[0]["json"] == {"a": 1}


# --- scroll and point in time ---------------------------------------------------------------------------------------


def test_scroll_loop_ends_on_the_empty_page():
    pages = osk.scroll_pages(
        [[osk.hit("p", "1", {"n": 1}), osk.hit("p", "2", {"n": 2})], [osk.hit("p", "3", {"n": 3})]]
    )
    stubs = [osk.stub("POST", "/p/_search", pages[0], query={"scroll": "5m"})]
    stubs += [
        osk.stub("POST", "/_search/scroll", pg, json={"scroll_id": "mockkit-scroll"}) | {"times": 1} for pg in pages[1:]
    ]
    stubs.append(osk.stub("DELETE", "/_search/scroll", {"succeeded": True, "num_freed": 1}))
    with HttpMock(stubs) as m:
        got = [h["_source"]["n"] for h in helpers.scan(client(m), index="p", query={"query": {"match_all": {}}})]
    assert got == [1, 2, 3]


def test_point_in_time_then_search_with_pit():
    stubs = [
        osk.stub("POST", "/p/_search/point_in_time", osk.pit("PIT1"), query={"keep_alive": "1m"}),
        osk.stub("POST", "/_search", osk.search([osk.hit("p", "1", {})], pit_id="PIT1"), json={"pit": {"id": "PIT1"}}),
    ]
    with HttpMock(stubs) as m:
        c = client(m)
        pid = c.transport.perform_request("POST", "/p/_search/point_in_time", params={"keep_alive": "1m"})["pit_id"]
        r = c.search(body={"pit": {"id": pid}, "query": {"match_all": {}}})
    assert r["pit_id"] == "PIT1"


# --- plugins: SQL and PPL ---------------------------------------------------------------------------------------


def test_sql_jdbc_csv_and_ppl():
    schema = [("name", "text"), ("qty", "integer")]
    stubs = [
        osk.sql_stub(osk.sql(schema, [["Kettle", 3]]), json={"query": "SELECT name, qty FROM products"}),
        osk.sql_stub(osk.csv_text(["name", "qty"], [["Kettle", 3]]), "csv"),
        osk.ppl_stub(osk.ppl(schema, [["Mug", 9]]), json={"query": "source=products | fields name, qty"}),
    ]
    with HttpMock(stubs) as m:
        c = client(m)
        r = c.transport.perform_request("POST", "/_plugins/_sql", body={"query": "SELECT name, qty FROM products"})
        assert r["datarows"] == [["Kettle", 3]] and r["schema"][1] == {"name": "qty", "type": "integer"}
        # opensearch-py has no text/csv decoder (same against a real cluster); any HTTP client reads it
        csv = requests.post(f"{m.url}/_plugins/_sql", params={"format": "csv"}, json={"query": "x"}, timeout=5)
        assert csv.headers["Content-Type"] == "text/csv" and csv.text.splitlines() == ["name,qty", "Kettle,3"]
        p = c.transport.perform_request("POST", "/_plugins/_ppl", body={"query": "source=products | fields name, qty"})
        assert p["datarows"] == [["Mug", 9]] and "status" not in p


def test_cat_text():
    assert osk.cat_text([["green", "open", "p"]], ["health", "status", "index"]) == (
        "health status index\ngreen  open   p\n"
    )


# --- auth and signing -------------------------------------------------------------------------------------------


def test_basic_auth_and_api_key_headers_are_matched():
    basic = {"authorization": {"$regex": "^Basic "}}
    with HttpMock([osk.stub("GET", "/", osk.info(), headers=basic)]) as m:
        assert client(m, http_auth=("admin", "admin")).info()["name"]
        with pytest.raises(Exception, match="501|no stub"):
            client(m, max_retries=0).info()


@pytest.mark.parametrize("region, hits", [("ap-southeast-1", 1), ("us-east-1", 0)])
def test_sigv4_region_is_checked(region, hits):
    auth = AWSV4SignerAuth(Credentials("AKID", "secret"), "ap-southeast-1", "aoss")
    stub = osk.search_stub("p", osk.search(), sigv4_service="aoss", sigv4_region=region)
    with HttpMock([stub]) as m:
        host, port = m.url.split("//")[1].split(":")
        c = OpenSearch(
            hosts=[{"host": host, "port": int(port)}],
            http_auth=auth,
            use_ssl=False,
            connection_class=RequestsHttpConnection,
            max_retries=0,
        )
        if hits:
            assert c.search(index="p", body={})["hits"]["hits"] == []
        else:
            with pytest.raises(Exception, match="501|no stub"):
                c.search(index="p", body={})


# --- async client -----------------------------------------------------------------------------------------------


@pytest.mark.filterwarnings("ignore:enable_cleanup_closed:DeprecationWarning")  # aiohttp, raised by opensearch-py
def test_async_client_search_and_bulk():
    stubs = [
        osk.search_stub("p", osk.search([osk.hit("p", "1", {"n": 1})])),
        osk.bulk_stub(
            osk.bulk(osk.bulk_item("index", "p", "1")), ndjson=[{"index": {"_index": "p", "_id": "1"}}, {"n": 1}]
        ),
    ]

    async def run(url: str):
        host, port = url.split("//")[1].split(":")
        c = AsyncOpenSearch(hosts=[{"host": host, "port": int(port)}], use_ssl=False)
        try:
            found = await c.search(index="p", body={})
            done = await c.bulk(body=[{"index": {"_index": "p", "_id": "1"}}, {"n": 1}])
            return found, done
        finally:
            await c.close()

    with HttpMock(stubs) as m:
        found, done = asyncio.run(run(m.url))
    assert found["hits"]["total"]["value"] == 1 and done["errors"] is False


# --- the AWS control plane: managed domains, Serverless, Ingestion -------------------------------------------------


def test_managed_domain_serverless_and_ingestion_control_plane():
    stubs = [
        {
            "service": "opensearch",
            "operation": "DescribeDomain",
            "match": {"DomainName": "orders"},
            "response": {
                "DomainStatus": {
                    "DomainId": "123/orders",
                    "DomainName": "orders",
                    "ARN": "arn:aws:es:ap-southeast-1:123:domain/orders",
                    "Processing": False,
                    "Endpoint": "search-orders.example.com",
                }
            },
        },
        {
            "service": "opensearchserverless",
            "operation": "ListCollections",
            "response": {"collectionSummaries": [{"id": "c1", "name": "logs", "status": "ACTIVE"}]},
        },
        {
            "service": "osis",
            "operation": "GetPipeline",
            "match": {"PipelineName": "ingest"},
            "response": {"Pipeline": {"PipelineName": "ingest", "Status": "ACTIVE", "MinUnits": 1, "MaxUnits": 2}},
        },
        {
            "service": "opensearch",
            "operation": "DescribeDomain",
            "match": {"DomainName": "gone"},
            "error": {"code": "ResourceNotFoundException", "message": "Domain not found", "status": 409},
        },
    ]
    with AwsMock(stubs):
        os_c = boto3.client("opensearch", region_name="ap-southeast-1")
        assert os_c.describe_domain(DomainName="orders")["DomainStatus"]["Endpoint"] == "search-orders.example.com"
        assert (
            boto3.client("opensearchserverless", region_name="ap-southeast-1").list_collections()[
                "collectionSummaries"
            ][0]["status"]
            == "ACTIVE"
        )
        assert (
            boto3.client("osis", region_name="ap-southeast-1").get_pipeline(PipelineName="ingest")["Pipeline"][
                "MaxUnits"
            ]
            == 2
        )
        with pytest.raises(os_c.exceptions.ResourceNotFoundException):
            os_c.describe_domain(DomainName="gone")


def test_a_control_plane_stub_with_a_wrong_key_is_refused():
    with pytest.raises(MockError):
        with AwsMock(
            [{"service": "opensearch", "operation": "DescribeDomain", "response": {"DomainStatus": {"Nope": 1}}}]
        ):
            boto3.client("opensearch", region_name="ap-southeast-1").describe_domain(DomainName="x")


def test_mock_file_text_round_trips(tmp_path):
    f = tmp_path / "m.json"
    f.write_text(osk.to_json([osk.search_stub("p", osk.search())], "one search"))
    from mockkit.spec import load

    assert load(f)["http"][0]["path"] == "/p/_search"


# --- HTTPS / TLS ----------------------------------------------------------------------------------------------------


def tls_client(m: HttpMock, **kw) -> OpenSearch:
    host, port = m.url.split("//")[1].split(":")
    return OpenSearch(
        hosts=[{"host": host, "port": int(port)}], use_ssl=True, verify_certs=True, ca_certs=m.ca_cert, **kw
    )


def test_https_search_with_certificate_checking_on():
    with HttpMock([osk.search_stub("p", osk.search([osk.hit("p", "1", {})]))], tls=True) as m:
        assert m.url.startswith("https://127.0.0.1:")
        assert tls_client(m).search(index="p", body={})["hits"]["total"]["value"] == 1


def test_https_bulk_gzip_and_basic_auth():
    stub = osk.bulk_stub(
        osk.bulk(osk.bulk_item("index", "p", "1")),
        ndjson=[{"index": {"_index": "p", "_id": "1"}}, {"n": 1}],
        headers={"authorization": {"$regex": "^Basic "}},
    )
    with HttpMock([stub], tls=True) as m:
        c = tls_client(m, http_auth=("admin", "admin"), http_compress=True)
        assert helpers.bulk(c, [{"_index": "p", "_id": "1", "_source": {"n": 1}}]) == (1, [])


def test_https_client_that_does_not_trust_the_ca_fails():
    with HttpMock([osk.stub("GET", "/", osk.info())], tls=True) as m:
        with pytest.raises(requests.exceptions.SSLError):
            requests.get(m.url, timeout=5)
        assert requests.get(m.url, timeout=5, verify=m.ca_cert).json()["version"]["distribution"] == "opensearch"
        assert requests.get(m.url.replace("127.0.0.1", "localhost"), timeout=5, verify=m.ca_cert).ok
    assert len(m.calls) == 2  # the refused handshake never reached a stub


def test_https_other_clients_httpx_and_urllib3():
    import ssl

    import httpx
    import urllib3

    with HttpMock([osk.stub("GET", "/", osk.info())], tls=True) as m:
        assert httpx.get(m.url, verify=ssl.create_default_context(cafile=m.ca_cert)).json()["name"] == "mockkit-node"
        pool = urllib3.PoolManager(ca_certs=m.ca_cert)
        assert pool.request("GET", m.url).status == 200


def test_https_sigv4_aoss():
    auth = AWSV4SignerAuth(Credentials("AKID", "secret"), "ap-southeast-1", "aoss")
    with HttpMock([osk.search_stub("p", osk.search(), sigv4_service="aoss")], tls=True) as m:
        host, port = m.url.split("//")[1].split(":")
        c = OpenSearch(
            hosts=[{"host": host, "port": int(port)}],
            http_auth=auth,
            use_ssl=True,
            verify_certs=True,
            ca_certs=m.ca_cert,
            connection_class=RequestsHttpConnection,
        )
        assert c.search(index="p", body={})["hits"]["hits"] == []


@pytest.mark.filterwarnings("ignore:enable_cleanup_closed:DeprecationWarning")
def test_https_async_client():
    import ssl

    async def run(m: HttpMock):
        host, port = m.url.split("//")[1].split(":")
        c = AsyncOpenSearch(
            hosts=[{"host": host, "port": int(port)}],
            use_ssl=True,
            ssl_context=ssl.create_default_context(cafile=m.ca_cert),
        )
        try:
            return await c.search(index="p", body={})
        finally:
            await c.close()
            await asyncio.sleep(0.25)  # aiohttp: a TLS connection closes after `close()` returns ("Graceful Shutdown")

    with HttpMock([osk.search_stub("p", osk.search([osk.hit("p", "1", {})]))], tls=True) as m:
        assert asyncio.run(run(m))["hits"]["total"]["value"] == 1


def test_https_connection_reset_fault():
    with HttpMock([{"method": "GET", "path": "/", "fault": "connection_reset"}], tls=True) as m:
        with pytest.raises(requests.exceptions.ConnectionError):
            requests.get(m.url, timeout=5, verify=m.ca_cert)


def test_ca_file_is_removed_when_the_server_stops_and_plain_http_has_none():
    import os

    m = HttpMock([], tls=True).start()
    path = m.ca_cert
    assert os.path.exists(path)
    m.stop()
    assert not os.path.exists(path)
    with HttpMock([]) as plain:
        assert plain.url.startswith("http://")
        with pytest.raises(MockError, match="plain HTTP"):
            _ = plain.ca_cert


@pytest.mark.mockkit(tls=True, env={"SEARCH_URL": "{url}", "SEARCH_CA": "{ca}"})
def test_marker_tls_and_env_ca(mockkit):
    import os

    assert os.environ["SEARCH_URL"].startswith("https://")
    assert os.environ["SEARCH_CA"].endswith(".pem") and os.path.exists(os.environ["SEARCH_CA"])


def test_remaining_builders_have_the_documented_shape():
    assert osk.doc("p", "1", {}, found=False) == {"_index": "p", "_id": "1", "found": False}
    assert osk.acknowledged() == {"acknowledged": True}
    assert osk.acknowledged("p") == {"acknowledged": True, "shards_acknowledged": True, "index": "p"}
    denied = osk.security_exception("bob")
    assert denied["status"] == 403 and "bob" in denied["error"]["reason"]
    assert osk.cluster_health("red")["unassigned_shards"] == 1


# --- roadmap 1.5: a _bulk answer must fit the request (end-of-test check of a Kit; HttpMock alone has none) -----


def _bulk_kit(*items):
    kit = Kit(settle=0)
    kit.load_doc({"http": [osk.bulk_stub(osk.bulk(*items))]})
    return kit


def test_a_bulk_answer_with_fewer_items_than_actions_fails_the_test():
    """3 documents sent, 1 item answered: helpers report 1 success and the 2 lost documents go unseen."""
    actions = [{"_index": "p", "_id": str(i), "_source": {"n": i}} for i in range(3)]
    kit = _bulk_kit(osk.bulk_item("index", "p", "0"))
    with pytest.raises(MockError, match=r"_bulk: the stub answers 1 item\(s\) for 3 action\(s\)"):
        with kit:
            ok, _ = helpers.bulk(client(kit), actions)
            assert ok == 1


def test_a_bulk_answer_with_one_item_per_action_passes_also_with_deletes():
    kit = _bulk_kit(osk.bulk_item("index", "p", "1"), osk.bulk_item("delete", "p", "2"))
    with kit:
        client(kit).bulk(body=[{"index": {"_id": "1"}}, {"n": 1}, {"delete": {"_id": "2"}}])
