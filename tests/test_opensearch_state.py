"""Design N, gaps F1 and F3: `_bulk` answers computed from the request, sequence numbers for optimistic concurrency,
and points in time that somebody opened. Shapes and messages: the OpenSearch REST API pages named in
`mockkit.opensearch_state`."""

import json

import jsonschema
import pytest
import requests
from opensearchpy import ConflictError, NotFoundError, OpenSearch, RequestError, helpers

from mockkit import HttpMock, Kit, MockError
from mockkit import opensearch as osk

BAD = osk.error("mapper_parsing_exception", "failed to parse field [price]", 400)
STORE = {"store": True}


def client(m, **kw):
    host, port = m.url.split("//")[1].split(":")
    return OpenSearch(hosts=[{"host": host, "port": int(port)}], use_ssl=False, max_retries=0, **kw)


def docs(*ids, op="index"):
    return [{"_op_type": op, "_index": "p", "_id": i, "_source": {"n": i}} for i in ids]


# --- _bulk answers computed from the request ---------------------------------------------------------------------


@pytest.mark.parametrize("compress", [False, True])
def test_a_bulk_stub_without_items_answers_one_item_per_action_in_order(compress):
    with HttpMock([osk.bulk_stub()]) as m:
        body = [
            {"index": {"_index": "p", "_id": "1"}}, {"n": 1},
            {"create": {"_index": "p", "_id": "2"}}, {"n": 2},
            {"update": {"_index": "q", "_id": "3"}}, {"doc": {"n": 3}},
            {"delete": {"_index": "q", "_id": "4"}},
            {"index": {"_index": "p"}}, {"n": 5},
            {"index": {"_index": "p", "_id": "1"}}, {"n": 6},
        ]  # fmt: skip
        got = client(m, http_compress=compress).bulk(body=body)
    assert got["errors"] is False
    flat = [(op, v["_index"], v["_id"], v["result"], v["status"]) for i in got["items"] for op, v in i.items()]
    generated = flat[4][2]
    assert len(generated) == 20
    assert flat == [
        ("index", "p", "1", "created", 201),
        ("create", "p", "2", "created", 201),
        ("update", "q", "3", "updated", 200),
        ("delete", "q", "4", "deleted", 200),
        ("index", "p", generated, "created", 201),
        ("index", "p", "1", "updated", 200),
    ]
    first, last = got["items"][0]["index"], got["items"][5]["index"]
    assert (first["_version"], first["_seq_no"], last["_version"], last["_seq_no"]) == (1, 0, 2, 3)


def test_the_index_of_the_path_and_a_single_delete():
    with HttpMock([osk.bulk_stub(index="p"), osk.bulk_stub()]) as m:
        assert client(m).bulk(index="p", body=[{"delete": {"_id": "1"}}])["items"][0]["delete"]["_index"] == "p"
        with pytest.raises(RequestError, match="index is missing"):
            client(m).bulk(body=[{"delete": {"_id": "1"}}])


def test_errors_where_the_stub_says_by_id_and_by_position():
    conflict = osk.version_conflict("p", "c")
    with HttpMock([osk.bulk_stub(errors={"b": BAD, 2: conflict})]) as m:
        ok, failed = helpers.bulk(client(m), docs("a", "b", "c", "d"), raise_on_error=False)
        assert ok == 2
        assert [(f["index"]["_id"], f["index"]["status"], f["index"]["error"]["type"]) for f in failed] == [
            ("b", 400, "mapper_parsing_exception"),
            ("c", 409, "version_conflict_engine_exception"),
        ]
        assert m.unused() == []


def test_a_bulk_error_that_fits_no_action_fails_the_test():
    kit = Kit(settle=0)
    kit.load_doc({"http": [osk.bulk_stub(errors={"zz": BAD})]})
    with pytest.raises(MockError, match=r"bulk_errors\[0\] fits no action"), kit:
        assert helpers.bulk(client(kit), docs("a")) == (1, [])


@pytest.mark.parametrize(
    "answer",
    [{"json": osk.bulk()}, {"json": {"errors": True}}, {"status": 429, "json": osk.rejected()}, {"text": "x"}],
    ids=["items", "errors-true", "429", "text"],
)
def test_a_stub_with_its_own_answer_keeps_it(answer):
    with HttpMock([{"method": "POST", "path": "/_bulk", **answer}]) as m:
        r = requests.post(f"{m.url}/_bulk", data='{"index": {"_index": "p"}}\n{"a": 1}\n', timeout=5)
        assert r.status_code == answer.get("status", 200)
        assert (r.json() if "json" in answer else r.text) == answer.get("json", answer.get("text"))


@pytest.mark.parametrize(
    "stub, why",
    [
        ({"path": "/_bulk", "json": osk.bulk(), "bulk_errors": []}, "no `items`"),
        ({"path": "/p/_search", "bulk_errors": []}, "goes with a `_bulk` path"),
        ({"path": "/_bulk", "bulk_errors": [{"error": {"type": "x"}}]}, "entry is"),
        ({"path": "/_bulk", "bulk_errors": [{"id": "1", "at": 1, "error": {"type": "x"}}]}, "entry is"),
        ({"path": "/_bulk", "bulk_errors": [{"id": "1", "eror": {}}]}, "entry is"),
    ],
)
def test_wrong_bulk_errors_fail_at_load(stub, why):
    with pytest.raises(MockError, match=why):
        HttpMock([{"method": "POST", **stub}])


# --- the store: sequence numbers ---------------------------------------------------------------------------------


def test_a_stale_if_seq_no_gives_409():
    with HttpMock(opensearch=STORE) as m:
        c = client(m)
        c.index(index="p", id="1", body={"stock": 3})
        seen = c.get(index="p", id="1")
        assert (seen["_source"], seen["_seq_no"], seen["_primary_term"], seen["_version"]) == ({"stock": 3}, 0, 1, 1)
        lock = {"if_seq_no": seen["_seq_no"], "if_primary_term": seen["_primary_term"]}
        done = c.index(index="p", id="1", body={"stock": 2}, **lock)
        assert (done["result"], done["_seq_no"], done["_version"]) == ("updated", 1, 2)
        for stale in (
            lambda: c.index(index="p", id="1", body={"stock": 1}, **lock),
            lambda: c.delete(index="p", id="1", **lock),
            lambda: c.update(index="p", id="1", body={"doc": {"stock": 1}}, **lock),
        ):
            with pytest.raises(ConflictError) as e:
                stale()
            assert e.value.error == "version_conflict_engine_exception"
            assert e.value.info["error"]["reason"] == (
                "[1]: version conflict, required seqNo [0], primary term [1]. "
                "current document has seqNo [1] and primary term [1]"
            )
        assert c.get(index="p", id="1")["_source"] == {"stock": 2}


def test_a_stale_seq_no_in_bulk_fails_only_its_action():
    with HttpMock(opensearch={"store": {"p": {"1": {"n": 1}}}}) as m:
        lock = {"if_seq_no": 7, "if_primary_term": 1}
        body = [{"index": {"_index": "p", "_id": "1", **lock}}, {"n": 2}, {"create": {"_index": "p", "_id": "2"}}, {}]
        got = client(m).bulk(body=body)
        assert got["errors"] is True
        assert [next(iter(i.values()))["status"] for i in got["items"]] == [409, 201]
        assert client(m).get(index="p", id="1")["_source"] == {"n": 1}


def test_create_update_upsert_noop_delete_and_missing_documents():
    with HttpMock(opensearch={"store": {"p": {"1": {"a": {"x": 1}, "b": 1}}}}) as m:
        c = client(m)
        with pytest.raises(ConflictError, match="version_conflict") as e:
            c.create(index="p", id="1", body={})
        assert "document already exists (current version [1])" in e.value.info["error"]["reason"]
        assert c.update(index="p", id="1", body={"doc": {"b": 1}})["result"] == "noop"
        assert c.update(index="p", id="1", body={"doc": {"a": {"y": 2}}})["_version"] == 2
        assert c.get_source(index="p", id="1") == {"a": {"x": 1, "y": 2}, "b": 1}
        with pytest.raises(NotFoundError, match="document_missing_exception"):
            c.update(index="p", id="2", body={"doc": {}})
        assert c.update(index="p", id="2", body={"doc": {"c": 1}, "doc_as_upsert": True})["result"] == "created"
        assert c.delete(index="p", id="2")["result"] == "deleted"
        assert c.exists(index="p", id="2") is False
        with pytest.raises(NotFoundError, match="not_found|404"):
            c.delete(index="p", id="2")
        slash = c.index(index="p", id="a/b c", body={"n": 1})
        assert slash["_id"] == "a/b c" and c.exists(index="p", id="a/b c")
        with pytest.raises(RequestError, match="ifSeqNo is set, but primary term is"):
            c.index(index="p", id="1", body={}, if_seq_no=1)


def test_stubs_answer_before_the_store_and_what_it_does_not_do_is_said():
    kit = Kit(settle=0, opensearch=STORE)
    kit.load_doc({"http": [osk.stub("GET", "/p/_doc/9", osk.doc("p", "9", {"from": "stub"}))]})
    with pytest.raises(MockError, match="opensearch store: it does not act on `version`"), kit:
        assert client(kit).get(index="p", id="9")["_source"] == {"from": "stub"}
        client(kit).index(index="p", id="1", body={}, refresh=True)
        assert [c.stub for c in kit.verify("PUT /p/_doc/1")] == ["opensearch store"]
        with pytest.raises(Exception, match="no stub"):
            client(kit).index(index="p", id="1", body={}, version=3, version_type="external")


def test_without_the_store_nothing_is_kept():
    with HttpMock([]) as m, pytest.raises(Exception, match="no stub"):
        client(m).index(index="p", id="1", body={})


# --- the store: points in time and scrolls -----------------------------------------------------------------------


def pit_search(m, pit_id):
    return client(m).search(body={"pit": {"id": pit_id, "keep_alive": "1m"}, "query": {"match_all": {}}})


def test_a_point_in_time_must_be_open():
    with HttpMock([osk.search_stub(None, osk.search())], opensearch=STORE) as m:
        c = client(m)
        with pytest.raises(NotFoundError) as e:
            pit_search(m, "made-up")
        assert e.value.info["error"]["root_cause"][0]["type"] == "search_context_missing_exception"
        pid = c.create_pit(index="p", params={"keep_alive": "1m"})["pit_id"]
        assert pit_search(m, pid)["hits"]["hits"] == []
        with pytest.raises(RequestError, match="cannot be used with point in time"):
            c.search(index="p", body={"pit": {"id": pid}})
        assert c.delete_pit(body={"pit_id": [pid]}) == {"pits": [{"successful": True, "pit_id": pid}]}
        with pytest.raises(NotFoundError):
            pit_search(m, pid)


def test_a_point_in_time_from_a_stub_counts_and_runs_out_on_the_clock():
    kit = Kit(settle=0, opensearch=STORE)
    pit = osk.stub("POST", "/p/_search/point_in_time", osk.pit("PIT1"))
    kit.load_doc({"http": [pit, osk.search_stub(None, osk.search(pit_id="PIT1"))]})
    with kit:
        client(kit).create_pit(index="p", params={"keep_alive": "1m"})
        pit_search(kit, "PIT1")
        kit.clock.advance(seconds=50)
        pit_search(kit, "PIT1")  # each search starts the time again
        kit.clock.advance(seconds=50)
        pit_search(kit, "PIT1")
        kit.clock.advance(seconds=61)
        with pytest.raises(NotFoundError):
            pit_search(kit, "PIT1")


def test_a_longer_keep_alive_in_a_search_lasts_and_a_shorter_one_does_not_shorten():
    """Point in Time API: "the PIT's keep-alive becomes the larger of the current value and the new value"."""
    kit = Kit(settle=0, opensearch=STORE)
    kit.load_doc({"http": [osk.search_stub(None, osk.search())]})
    with kit:
        c = client(kit)
        pid = c.create_pit(index="p", params={"keep_alive": "1m"})["pit_id"]

        def search(keep):
            c.search(body={"pit": {"id": pid, "keep_alive": keep}})

        search("10m")
        kit.clock.advance(minutes=9)
        search("1m")
        kit.clock.advance(minutes=9)
        search("1m")
        kit.clock.advance(minutes=11)
        with pytest.raises(NotFoundError):
            search("1m")


def test_choosing_the_date_does_not_close_a_point_in_time():
    from datetime import datetime, timezone

    kit = Kit(settle=0, opensearch=STORE)
    kit.load_doc({"http": [osk.search_stub(None, osk.search())]})
    with kit:
        pid = client(kit).create_pit(index="p", params={"keep_alive": "1m"})["pit_id"]
        kit.clock.set(datetime(2031, 1, 1, tzinfo=timezone.utc))
        pit_search(kit, pid)


def test_a_scroll_must_come_from_a_search_and_is_gone_after_clear():
    pages = osk.scroll_pages([[osk.hit("p", "1", {})]])
    stubs = [osk.search_stub("p", pages[0]), osk.stub("POST", "/_search/scroll", pages[1])]
    with HttpMock(stubs, opensearch=STORE) as m:
        c = client(m)
        with pytest.raises(NotFoundError):
            c.scroll(body={"scroll_id": "mockkit-scroll"})
        assert len(list(helpers.scan(c, index="p"))) == 1  # opens, reads to the end and clears it
        with pytest.raises(NotFoundError):
            c.scroll(body={"scroll_id": "mockkit-scroll"})


# --- the mock file -----------------------------------------------------------------------------------------------


def test_the_keys_work_in_a_mock_file_and_are_in_the_schema(tmp_path):
    doc = {
        "opensearch": {"store": {"p": {"1": {"n": 1}}}},
        "http": [
            {
                "method": "POST",
                "path": "/_bulk",
                "bulk_errors": [{"at": 0, "status": 429, "error": {"type": "rejected", "reason": "busy"}}],
            }
        ],
    }
    (tmp_path / "a.json").write_text(json.dumps(doc))
    from pathlib import Path

    import mockkit

    schema = json.loads((Path(mockkit.__file__).parent / "schema" / "mock-file.schema.json").read_text())
    jsonschema.validate(doc, schema)
    with Kit("a.json", base=tmp_path, settle=0) as kit:
        got = client(kit).bulk(body=[{"delete": {"_index": "p", "_id": "1"}}, {"delete": {"_index": "p", "_id": "2"}}])
        assert [next(iter(i.values()))["status"] for i in got["items"]] == [429, 404]
        assert client(kit).exists(index="p", id="1")  # the failed action changed nothing
    for bad in ({"opensearch": {"stores": True}}, {"opensearch": {"store": {"p": [1]}}}):
        with pytest.raises(MockError, match="`opensearch"):
            Kit().load_doc(bad)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, schema)
