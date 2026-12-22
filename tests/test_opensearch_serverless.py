"""Design N, gap F4: OpenSearch Serverless has a subset of the API. The list is AWS's page of supported operations
(data/opensearch-serverless.json); a call outside it fails as it would on a collection, whatever the stubs say."""

import json
import re
from pathlib import Path

import pytest
import requests
from botocore.credentials import Credentials
from opensearchpy import AWSV4SignerAuth, NotFoundError, OpenSearch, RequestError, RequestsHttpConnection, helpers

import mockkit
from mockkit import HttpMock, Kit, MockError
from mockkit import opensearch as osk

ROWS = json.loads((Path(mockkit.__file__).parent / "data" / "opensearch-serverless.json").read_text())
CREDS = ("AKIDEXAMPLE", "secret")


def client(m, **kw):
    host, port = m.url.split("//")[1].split(":")
    return OpenSearch(hosts=[{"host": host, "port": int(port)}], use_ssl=False, max_retries=0, **kw)


def serverless(*stubs, kind=True, **kw):
    return HttpMock(list(stubs), opensearch={"serverless": kind, **kw})


def test_a_stored_script_call_fails_and_a_search_passes():
    script = osk.stub("PUT", "/_scripts/rank", osk.acknowledged())
    with serverless(script, osk.search_stub("p", osk.search())) as m:
        assert client(m).search(index="p", body={"query": {"match_all": {}}})["hits"]["hits"] == []
        with pytest.raises(NotFoundError) as e:
            client(m).put_script(id="rank", body={"script": {"lang": "painless", "source": "1"}})
        reason = e.value.info["error"]["reason"]
        assert "does not support PUT /_scripts/rank" in reason and "serverless-genref.html" in reason
        assert m.unused() == ["inline#http[0]"]  # the stub did not hide it


def test_a_search_that_names_a_stored_script_fails_and_an_inline_script_passes():
    with serverless(osk.search_stub("p", osk.search())) as m:
        sort = {"_script": {"type": "number", "order": "asc", "script": {"source": "1", "lang": "painless"}}}
        client(m).search(index="p", body={"sort": sort})
        sort["_script"]["script"] = {"id": "rank"}
        with pytest.raises(RequestError, match="inline scripts in searches"):
            client(m).search(index="p", body={"sort": sort})
        with pytest.raises(RequestError, match="inline scripts in searches"):
            client(m).update(index="p", id="1", body={"script": {"source": "ctx._source.n = 1"}})


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.info(),
        lambda c: c.cluster.health(),
        lambda c: c.indices.refresh(index="p"),
        lambda c: c.scroll(body={"scroll_id": "x"}),
        lambda c: c.delete_by_query(index="p", body={"query": {}}),
        lambda c: c.reindex(body={}),
        lambda c: c.nodes.info(),
        lambda c: c.snapshot.get_repository(),
    ],
    ids=["info", "health", "refresh", "scroll", "delete_by_query", "reindex", "nodes", "snapshot"],
)
def test_api_families_that_serverless_does_not_have(call):
    with serverless() as m, pytest.raises(NotFoundError):
        call(client(m))


def test_every_listed_operation_passes():
    rows = [r["operation"].split(" ") for r in ROWS["operations"] + ROWS["added"]]
    calls = [(m, re.sub(r"\{\w+\}", "x", p.replace("{index}", "logs-1"))) for m, p in rows]
    with serverless(*({"method": m, "path": p, "text": "ok"} for m, p in calls)) as server:
        refused = [(m, p) for m, p in calls if requests.request(m, server.url + p, timeout=5).status_code != 200]
    assert refused == []


def test_the_list_names_its_source_and_date():
    assert ROWS["source"].endswith("/serverless-genref.html") and ROWS["read"] == "2026-12-22"
    assert len(ROWS["operations"]) == 148 and all(r["why"] for r in ROWS["added"])


def test_document_ids_are_for_search_collections_only():
    with serverless(kind="vectorsearch", store=True) as m:
        assert client(m).index(index="p", body={"v": 1})["result"] == "created"
        with pytest.raises(RequestError, match="Document ID is not supported"):
            client(m).index(index="p", id="1", body={"v": 1})
        ok, failed = helpers.bulk(client(m), [{"_index": "p", "_id": "1"}, {"_index": "p"}], raise_on_error=False)
        assert ok == 1 and "Document ID is not supported" in failed[0]["index"]["error"]["reason"]
    with serverless(store=True) as m:
        assert client(m).index(index="p", id="1", body={"v": 1})["_id"] == "1"


def test_a_time_series_collection_takes_no_upsert():
    """serverless-overview.html: "For time series collections, you can't index by custom document ID or update by upsert
    requests"; an update by document ID is allowed."""
    upserts = [{"doc": {"a": 1}, "doc_as_upsert": True}, {"doc": {"a": 1}, "upsert": {"a": 1}}]
    for kind, refused in (("timeseries", 2), ("search", 0)):
        with serverless(osk.bulk_stub(), kind=kind) as m:
            body = [
                x for line in (*upserts, {"doc": {"a": 1}}) for x in ({"update": {"_index": "p", "_id": "1"}}, line)
            ]
            items = [i["update"] for i in client(m).bulk(body=body)["items"]]
            assert [i["status"] for i in items] == [400] * refused + [200] * (3 - refused), kind
            assert all("upsert" in i["error"]["reason"] for i in items[:refused])


def test_off_unless_asked():
    with HttpMock([osk.stub("GET", "/", osk.info())]) as m:
        assert client(m).info()["name"]


def test_the_mock_file_and_a_signed_client(tmp_path):
    doc = {
        "opensearch": {"serverless": "search"},
        "require_sigv4": "aoss",
        "sigv4_credentials": {"access_key": CREDS[0], "secret_key": CREDS[1]},
        "http": [osk.search_stub("p", osk.search())],
    }
    (tmp_path / "a.json").write_text(json.dumps(doc))
    with Kit("a.json", base=tmp_path, settle=0) as kit:
        auth = AWSV4SignerAuth(Credentials(*CREDS), "eu-west-1", "aoss")
        c = client(kit, http_auth=auth, connection_class=RequestsHttpConnection)
        assert c.search(index="p", body={})["hits"]["hits"] == []
        with pytest.raises(NotFoundError):
            c.get_script(id="rank")
    with pytest.raises(MockError, match="`opensearch.serverless` is true or one of"):
        Kit().load_doc({"opensearch": {"serverless": "vector"}})


def test_the_json_shown_in_the_guide_loads():
    page = Path(__file__).resolve().parent.parent / "docs" / "opensearch.md"
    blocks = re.findall(r"```json\n(.*?)```", page.read_text(encoding="utf-8"), re.S)
    assert len(blocks) >= 3
    for block in blocks:
        Kit(settle=0).load_doc(json.loads(block))


@pytest.mark.mockkit(opensearch={"serverless": True})
def test_the_marker(mockkit):
    with pytest.raises(NotFoundError):
        client(mockkit).info()
