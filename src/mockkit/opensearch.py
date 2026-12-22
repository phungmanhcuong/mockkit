"""Answers shaped like OpenSearch's, for HTTP stubs: search, bulk, scroll, point in time, SQL, PPL, errors.

Each function returns a plain dict (a response body); each `*_stub` function returns an HTTP stub for
`HttpMock([...])`, `mockkit.http.add([...])` or a mock file (`json.dump` it). Shapes follow the OpenSearch REST API
(the `opensearch-py` client reads exactly these keys). Nothing here talks to a cluster."""

from __future__ import annotations

import json
from typing import Any

# --- response bodies ---------------------------------------------------------------------------------------------


def hit(index: str, id: str, source: dict, score: float | None = 1.0, **extra: Any) -> dict:
    """One entry of `hits.hits`. Extra keys (`sort`, `highlight`, `fields`, `_routing`, `inner_hits`) are kept."""
    return {"_index": index, "_id": id, "_score": score, "_source": source, **extra}


def search(
    hits: list[dict] | None = None,
    total: int | None = None,
    *,
    took: int = 3,
    aggregations: dict | None = None,
    scroll_id: str | None = None,
    pit_id: str | None = None,
    timed_out: bool = False,
    shards: int = 1,
    relation: str = "eq",
) -> dict:
    """A `_search` answer. `total` defaults to the number of hits; `max_score` is the highest score."""
    hits = hits or []
    scores = [h["_score"] for h in hits if h.get("_score") is not None]
    body: dict = {
        "took": took,
        "timed_out": timed_out,
        "_shards": {"total": shards, "successful": shards, "skipped": 0, "failed": 0},
        "hits": {
            "total": {"value": len(hits) if total is None else total, "relation": relation},
            "max_score": max(scores) if scores else None,
            "hits": hits,
        },
    }
    if aggregations is not None:
        body["aggregations"] = aggregations
    if scroll_id is not None:
        body["_scroll_id"] = scroll_id
    if pit_id is not None:
        body["pit_id"] = pit_id
    return body


def scroll_pages(pages: list[list[dict]], scroll_id: str = "mockkit-scroll") -> list[dict]:
    """Answers for one scroll: the first page, each next page, then an empty page that ends the loop."""
    total = sum(len(p) for p in pages)
    return [search(p, total, scroll_id=scroll_id) for p in [*pages, []]]


def msearch(*responses: dict) -> dict:
    """A `_msearch` answer; a response may be an `error(...)` body, which gets its own `status`."""
    out = [{**r, "status": r.get("status", 200)} for r in responses]
    return {"took": 2, "responses": out}


def count(n: int, shards: int = 1) -> dict:
    return {"count": n, "_shards": {"total": shards, "successful": shards, "skipped": 0, "failed": 0}}


def bulk_item(op: str, index: str, id: str, status: int | None = None, error: dict | None = None) -> dict:
    """One item of a `_bulk` answer: op is index, create, update or delete."""
    if error is not None:
        return {op: {"_index": index, "_id": id, "status": status or error.get("status", 400), "error": error["error"]}}
    result = {"index": "created", "create": "created", "update": "updated", "delete": "deleted"}[op]
    code = status or (201 if result == "created" else 200)
    return {
        op: {
            "_index": index,
            "_id": id,
            "_version": 1,
            "result": result,
            "_shards": {"total": 2, "successful": 1, "failed": 0},
            "_seq_no": 0,
            "_primary_term": 1,
            "status": code,
        }
    }


def bulk(*items: dict, took: int = 5) -> dict:
    """A `_bulk` answer; `errors` is true when any item has an error, as OpenSearch sets it."""
    return {"took": took, "errors": any("error" in next(iter(i.values())) for i in items), "items": list(items)}


def doc(index: str, id: str, source: dict, version: int = 1, found: bool = True) -> dict:
    """A `GET /index/_doc/id` answer (`found: false` has no source and goes with status 404)."""
    if not found:
        return {"_index": index, "_id": id, "found": False}
    return {
        "_index": index,
        "_id": id,
        "_version": version,
        "_seq_no": 0,
        "_primary_term": 1,
        "found": True,
        "_source": source,
    }


def written(index: str, id: str, result: str = "created", version: int = 1) -> dict:
    """The answer to indexing, updating or deleting one document (`result`: created, updated, deleted, noop)."""
    return {
        "_index": index,
        "_id": id,
        "_version": version,
        "result": result,
        "_shards": {"total": 2, "successful": 1, "failed": 0},
        "_seq_no": version - 1,
        "_primary_term": 1,
    }


def acknowledged(index: str | None = None) -> dict:
    """Create/delete index, put mapping, put template: `{"acknowledged": true}` (+ `index` for create)."""
    body: dict = {"acknowledged": True}
    if index is not None:
        body.update(shards_acknowledged=True, index=index)
    return body


def cluster_health(status: str = "green", name: str = "mockkit", nodes: int = 1) -> dict:
    return {
        "cluster_name": name,
        "status": status,
        "timed_out": False,
        "number_of_nodes": nodes,
        "number_of_data_nodes": nodes,
        "active_primary_shards": 1,
        "active_shards": 1,
        "relocating_shards": 0,
        "initializing_shards": 0,
        "unassigned_shards": 0 if status == "green" else 1,
        "active_shards_percent_as_number": 100.0 if status == "green" else 50.0,
    }


def info(version: str = "2.17.0", name: str = "mockkit-node", distribution: str = "opensearch") -> dict:
    """`GET /`: the first call most clients make (some check `version.distribution`)."""
    return {
        "name": name,
        "cluster_name": "mockkit",
        "cluster_uuid": "mockkit-cluster-uuid",
        "version": {
            "distribution": distribution,
            "number": version,
            "build_type": "tar",
            "lucene_version": "9.11.1",
            "minimum_wire_compatibility_version": "7.10.0",
            "minimum_index_compatibility_version": "7.0.0",
        },
        "tagline": "The OpenSearch Project: https://opensearch.org/",
    }


def pit(pit_id: str = "mockkit-pit") -> dict:
    """`POST /index/_search/point_in_time`."""
    return {"pit_id": pit_id, "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0}}


def error(kind: str, reason: str, status: int, **extra: Any) -> dict:
    """An OpenSearch error body. Use with `"status": <same status>` in the stub."""
    cause = {"type": kind, "reason": reason, **extra}
    return {"error": {"root_cause": [cause], **cause}, "status": status}


def index_not_found(index: str) -> dict:
    return error(
        "index_not_found_exception", f"no such index [{index}]", 404, index=index, index_uuid="_na_", resource_id=index
    )


def version_conflict(index: str, id: str, why: str = "document already exists") -> dict:
    return error("version_conflict_engine_exception", f"[{id}]: version conflict, {why}", 409, index=index)


def rejected() -> dict:
    """429 from a cluster under load: clients retry it."""
    return error("es_rejected_execution_exception", "rejected execution of coordinating operation", 429)


def security_exception(user: str = "mockkit") -> dict:
    return error("security_exception", f"no permissions for [indices:data/read/search] and User [name={user}]", 403)


def sql(schema: list[tuple[str, str]], rows: list[list], total: int | None = None, status: int = 200) -> dict:
    """SQL plugin, `format=jdbc` (default): `schema` is [(name, type), ...]."""
    return {
        "schema": [{"name": n, "type": t} for n, t in schema],
        "datarows": rows,
        "total": len(rows) if total is None else total,
        "size": len(rows),
        "status": status,
    }


def ppl(schema: list[tuple[str, str]], rows: list[list]) -> dict:
    """PPL plugin answer: the same shape as SQL's `jdbc` format without `status`."""
    body = sql(schema, rows)
    body.pop("status")
    return body


def csv_text(header: list[str], rows: list[list]) -> str:
    """SQL `format=csv` body (the stub answers it as `text`, with `Content-Type: text/csv`)."""
    return "\n".join(",".join(str(c) for c in r) for r in [header, *rows]) + "\n"


def cat_text(rows: list[list], header: list[str] | None = None) -> str:
    """`_cat/*` plain text: space-padded columns, a header row only with `?v`."""
    table = [header, *rows] if header else rows
    widths = [max(len(str(r[i])) for r in table) for i in range(len(table[0]))]
    return "\n".join(" ".join(str(c).ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in table) + "\n"


# --- ready-made stubs --------------------------------------------------------------------------------------------


def stub(method: str, path: str, body: Any = None, status: int = 200, **match: Any) -> dict:
    """An HTTP stub. `match` keys are those of a mock file (`json`, `query`, `ndjson`, `sigv4_service`, ...)."""
    out: dict = {"method": method, "path": path}
    if match:
        out["match"] = match
    out["status"] = status
    if isinstance(body, str):
        out["text"] = body
    elif body is not None:
        out["json"] = body
    return out


def search_stub(index: str | None, response: dict, **match: Any) -> dict:
    """`POST /<index>/_search` (all indices when `index` is None)."""
    return stub("POST", f"/{index}/_search" if index else "/_search", response, **match)


def bulk_stub(
    response: dict | None = None, index: str | None = None, *, errors: dict[str | int, dict] | None = None, **match: Any
) -> dict:
    """`POST /_bulk`. Without a `response` mockkit computes it from the request: one item per action, in order.
    `errors` makes actions fail: {document id, or position from 0: an `error(...)` body}."""
    out = stub("POST", f"/{index}/_bulk" if index else "/_bulk", response, **match)
    if errors:
        out["bulk_errors"] = [
            {
                ("at" if isinstance(key, int) else "id"): key,
                "status": body["status"],
                "error": {k: v for k, v in body["error"].items() if k != "root_cause"},
            }
            for key, body in errors.items()
        ]
    return out


def error_stub(method: str, path: str, body: dict, **match: Any) -> dict:
    """An error answer whose HTTP status is the one in the body."""
    return stub(method, path, body, status=body["status"], **match)


def sql_stub(response: dict | str, fmt: str = "jdbc", **match: Any) -> dict:
    """`POST /_plugins/_sql` (`format` goes in the query string; csv/txt/raw answers are text)."""
    if "query" not in match and fmt != "jdbc":
        match["query"] = {"format": fmt}
    out = stub("POST", "/_plugins/_sql", response, **match)
    if fmt in ("csv", "txt", "raw"):
        out["headers"] = {"Content-Type": "text/csv" if fmt == "csv" else "text/plain"}
    return out


def ppl_stub(response: dict, **match: Any) -> dict:
    return stub("POST", "/_plugins/_ppl", response, **match)


def to_json(stubs: list[dict], description: str = "") -> str:
    """A mock file's text for these stubs."""
    return json.dumps({"description": description, "http": stubs} if description else {"http": stubs}, indent=2)
