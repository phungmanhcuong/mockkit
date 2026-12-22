"""What `mockkit.opensearch` cannot do with a fixed answer: `_bulk` items computed from the request, a small store
(document versions, points in time, scrolls) and the APIs OpenSearch Serverless does not have. All of it is off until a
stub or a mock file asks for it. It is not a search engine: `_search` hits always come from stubs.

Behaviour follows the REST API pages (https://docs.opensearch.org/latest/api-reference/document-apis/bulk/,
.../index-document/, .../update-document/, .../search-apis/point-in-time-api/) and, for messages those pages do not
show, the source of OpenSearch 2.19 (VersionConflictEngineException, SearchContextMissingException, DocWriteRequest,
RestSearchAction, ClearScrollResponse)."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .opensearch import error, version_conflict, written
from .spec import MockError

BULK_OPS = ("index", "create", "update", "delete")
COLLECTION_TYPES = ("search", "timeseries", "vectorsearch")
NOT_KEPT = ("version", "version_type", "pipeline")  # parameters the store does not act on: it says so, not guesses
UNITS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001, "micros": 1e-6, "nanos": 1e-9}
Answer = tuple[int, dict]


def check_opensearch(value: Any, src: str) -> dict[str, Any]:
    """The `opensearch` settings of a mock file, Kit or HttpMock: {"serverless": collection type or None,
    "store": {index: {id: source}} or None}."""
    if not isinstance(value, dict) or set(value) - {"serverless", "store"}:
        raise MockError(f"{src}: `opensearch` is an object with `serverless` and/or `store`, got {value!r}")
    kind, docs = value.get("serverless", False), value.get("store", False)
    if not isinstance(kind, bool) and kind not in COLLECTION_TYPES:
        raise MockError(f"{src}: `opensearch.serverless` is true or one of {list(COLLECTION_TYPES)}, got {kind!r}")
    seeded = isinstance(docs, dict) and all(
        isinstance(by_id, dict) and all(isinstance(d, dict) for d in by_id.values()) for by_id in docs.values()
    )
    if not isinstance(docs, bool) and not seeded:
        raise MockError(f"{src}: `opensearch.store` is true or {{index: {{id: document}}}}, got {docs!r}")
    return {
        "serverless": "search" if kind is True else kind or None,
        "store": docs if seeded else ({} if docs else None),
    }


def check_bulk_errors(e: dict, src: str) -> None:
    """`bulk_errors` of an HTTP stub: which actions of a `_bulk` request fail, and with what."""
    given = e["bulk_errors"]
    if not e["path"].rstrip("/").endswith("/_bulk") or not computes_bulk(e):
        raise MockError(f"{src}: `bulk_errors` goes with a `_bulk` path and no `items`: mockkit computes the items")
    if not isinstance(given, list) or not all(isinstance(x, dict) for x in given):
        raise MockError(f"{src}: `bulk_errors` must be a list of objects")
    for x in given:
        cause, at = x.get("error"), x.get("at", 0)
        fits = (
            not set(x) - {"id", "at", "status", "error"}
            and ("id" in x) != ("at" in x)
            and isinstance(x.get("id", ""), str)
            and (isinstance(at, int) and not isinstance(at, bool) and at >= 0)
            and isinstance(x.get("status", 400), int)
            and (isinstance(cause, dict) and isinstance(cause.get("type"), str))
        )
        if not fits:
            raise MockError(
                f'{src}: a `bulk_errors` entry is {{"id": "7", "status": 400, "error": {{"type": ..., "reason": ...}}}}'
                f' (or "at": 0 for the first action), got {x!r}'
            )


# --- _bulk -------------------------------------------------------------------------------------------------------


def computes_bulk(e: dict) -> bool:
    """Does this stub leave the items of a `_bulk` answer to mockkit? A stub with items, another body, an error status
    or `"errors": true` (which item failed is not known) answers as written."""
    body = e.get("json")
    return (
        str(e.get("path", "")).rstrip("/").endswith("/_bulk")
        and e.get("status", 200) == 200
        and not e.keys() & {"text", "body_b64", "fault"}
        and (body is None or isinstance(body, dict) and not body.keys() & {"items", "error"})
        and (body or {}).get("errors") is not True
    )


def bulk_actions(req: dict) -> list[tuple[str, dict, Any]] | None:
    """(operation, its metadata, the document line or None) per action of a `_bulk` body; None when it is not one."""
    lines = req.get("ndjson") or ([req["json"]] if isinstance(req.get("json"), dict) else [])
    out: list[tuple[str, dict, Any]] = []
    rest = iter(lines)
    for line in rest:
        op = next(iter(line)) if isinstance(line, dict) and len(line) == 1 else None
        if op not in BULK_OPS or not isinstance(line[op], dict):
            return None
        source = None if op == "delete" else next(rest, None)
        if op != "delete" and not isinstance(source, dict):
            return None
        out.append((op, line[op], source))
    return out or None


# --- the store ---------------------------------------------------------------------------------------------------


def _segments(req: dict) -> list[str]:
    """The path split at `/` before it is decoded: an id may hold an encoded slash."""
    return [unquote(p) for p in req["_sig"]["path"].strip("/").split("/")]


def _seconds(text: Any) -> float | None:
    found = re.fullmatch(r"([0-9]+)(d|h|ms|m|s|micros|nanos)", str(text))
    return int(found.group(1)) * UNITS[found.group(2)] if found else None


def _merged(old: dict, new: dict) -> dict:
    """A partial update: objects merge, everything else is replaced (null too)."""
    out = dict(old)
    for k, v in new.items():
        out[k] = _merged(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _invalid(problem: str) -> Answer:
    return 400, error("action_request_validation_exception", f"Validation Failed: 1: {problem};", 400)


class Store:
    """Documents by index and id, each with its `_version` and `_seq_no`, and the open search contexts.

    `assume=True` is for one `_bulk` request without a store: a document that an action needs is taken to exist."""

    def __init__(
        self,
        docs: dict,
        now: Callable[[], float],
        ids: Iterator[int],
        assume: bool = False,
        elapsed: Callable[[], float] = lambda: 0.0,
    ) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.contexts: dict[str, dict[str, Any]] = {}  # point-in-time or scroll id -> kind, keep (seconds), until
        self._now, self._ids, self._assume = now, ids, assume
        self._elapsed = elapsed  # seconds the test moved its clock: what a keep_alive runs out on
        self._seqs: dict[str, int] = {}
        for index, by_id in docs.items():
            for id, source in by_id.items():
                self.write("index", index, id, source, {})

    # -- documents

    def write(self, op: str, index: str, id: str | None, line: Any, meta: dict) -> Answer | str:
        """One write as OpenSearch does it; text: what the store does not do."""
        if other := [k for k in NOT_KEPT if k in meta]:
            if not self._assume:
                return f"it does not act on `{other[0]}`; give this request a stub"
        id = f"mockkit-{next(self._ids):012d}" if id is None else id
        old = self.docs.get((index, id))
        seq, term = meta.get("if_seq_no"), meta.get("if_primary_term")
        if old is None and self._assume and (op in ("update", "delete") or seq is not None):
            old = {"source": {}, "version": 1, "seq": int(seq or 0), "term": int(term or 1)}
        live = old is not None and old["source"] is not None
        if seq is not None and term is None:
            return _invalid("ifSeqNo is set, but primary term is [0]")
        if seq is None and term is not None:
            return _invalid(f"ifSeqNo is unassigned, but primary term is [{term}]")
        if seq is not None and term is not None:
            if old is None or not live:
                why = f"required seqNo [{seq}], primary term [{term}]. but no document was found"
                return 409, version_conflict(index, id, why)
            if (int(seq), int(term)) != (old["seq"], old["term"]):
                return 409, version_conflict(
                    index,
                    id,
                    f"required seqNo [{seq}], primary term [{term}]. current document has seqNo [{old['seq']}] "
                    f"and primary term [{old['term']}]",
                )
        version = old["version"] if old is not None else 0
        source, result = line, "updated" if live else "created"
        if op == "create" and live:
            return 409, version_conflict(index, id, f"document already exists (current version [{version}])")
        if op == "update":
            if "script" in line and not self._assume:
                return "it does not run scripts; give this request a stub"
            if live and old is not None:
                source = _merged(old["source"], line.get("doc", {}))
                if source == old["source"] and line.get("detect_noop", True) and not self._assume:
                    body = written(index, id, "noop", version)
                    return 200, {**body, "_shards": {"total": 0, "successful": 0, "failed": 0}, "_seq_no": old["seq"]}
            elif "upsert" in line or line.get("doc_as_upsert"):
                source = line.get("doc", {}) if line.get("doc_as_upsert") else line["upsert"]
            else:
                return 404, error("document_missing_exception", f"[{id}]: document missing", 404, index=index)
        if op == "delete":
            source, result = None, "deleted" if live else "not_found"
        number = self._seqs.get(index, 0)
        self._seqs[index] = number + 1
        self.docs[(index, id)] = {"source": copy.deepcopy(source), "version": version + 1, "seq": number, "term": 1}
        status = {"created": 201, "not_found": 404}.get(result, 200)
        return status, {**written(index, id, result, version + 1), "_seq_no": number}

    def bulk(self, req: dict, errors: list[dict], serverless: str | None) -> Answer | str | None:
        """The answer to a `_bulk` request: one item per action, in order. None: the body is not one."""
        actions = bulk_actions(req)
        if actions is None:
            return None
        path = _segments(req)
        in_path = path[0] if len(path) > 1 else None
        if any(not meta.get("_index", in_path) for _, meta, _ in actions):
            return _invalid("index is missing")
        items = []
        for i, (op, meta, line) in enumerate(actions):
            index, id = str(meta.get("_index", in_path)), None if meta.get("_id") is None else str(meta["_id"])
            wanted = next((x for x in errors if x.get("at") == i or (id is not None and x.get("id") == id)), None)
            got: Answer | str
            if wanted is not None:
                wanted["_hit"] = True
                got = wanted.get("status", 400), {"error": {"reason": "mockkit: bulk_errors", **wanted["error"]}}
            elif id is not None and op in ("index", "create") and serverless not in (None, "search"):
                got = _no_custom_id()
            elif op == "update" and serverless == "timeseries" and ("upsert" in line or line.get("doc_as_upsert")):
                # serverless-overview.html: "you can't index by custom document ID or update by upsert requests"
                reason = "mockkit: a time series collection of OpenSearch Serverless takes no update by upsert"
                got = 400, error("illegal_argument_exception", reason, 400)
            else:
                got = self.write(op, index, id, line, meta)
            if isinstance(got, str):
                return got
            status, body = got
            if "error" in body:
                cause = {k: v for k, v in body["error"].items() if k != "root_cause"}
                body = {"_index": index, "_id": id, "error": cause}
            items.append({op: {**body, "status": status}})
        return 200, {"took": 5, "errors": any("error" in next(iter(i.values())) for i in items), "items": items}

    # -- points in time and scrolls

    def _open(self, id: str, kind: str, keep: float | None) -> None:
        self.contexts[id] = {"kind": kind, "keep": keep, "until": None if keep is None else self._elapsed() + keep}

    def _used(self, id: Any, kind: str, keep: float | None) -> Answer | None:
        """A search uses a context: refused when it is not open; else its time starts again."""
        ctx = self.contexts.get(id) if isinstance(id, str) else None
        if ctx is None or ctx["kind"] != kind or (ctx["until"] is not None and self._elapsed() > ctx["until"]):
            cause = {"type": "search_context_missing_exception", "reason": f"No search context found for id [{id}]"}
            body = error("search_phase_execution_exception", "all shards failed", 404, phase="query", grouped=True)
            body["error"]["root_cause"] = [cause]
            return 404, body
        longest = max((k for k in (keep, ctx["keep"]) if k is not None), default=None)
        self._open(id, kind, longest)
        return None

    def refusal(self, req: dict) -> Answer | None:
        """Before the stubs: a search on a point in time or scroll nobody opened, that is closed or has run out."""
        path, body = _segments(req), req["json"] if isinstance(req["json"], dict) else {}
        if req["method"] == "DELETE":
            return None
        if path[-1] == "_search" and isinstance(body.get("pit"), dict):
            if len(path) > 1:
                return _invalid("[indices] cannot be used with point in time")
            return self._used(body["pit"].get("id"), "point in time", _seconds(body["pit"].get("keep_alive")))
        if path[:2] == ["_search", "scroll"]:
            id = path[2] if len(path) > 2 else req["query"].get("scroll_id") or body.get("scroll_id")
            return self._used(id, "scroll", _seconds(req["query"].get("scroll") or body.get("scroll")))
        return None

    def learn(self, req: dict, answer: Any, status: int) -> None:
        """A stub answered: an id it handed out is open now, one the request closed is not."""
        if status >= 300:
            return
        if req["method"] == "DELETE":
            self._close(req)
        elif isinstance(answer, dict):
            query, body = req["query"], req["json"] if isinstance(req["json"], dict) else {}
            if isinstance(answer.get("pit_id"), str):
                asked = query.get("keep_alive") or (body.get("pit") or {}).get("keep_alive")
                if answer["pit_id"] not in self.contexts:
                    self._open(answer["pit_id"], "point in time", _seconds(asked))
            if isinstance(answer.get("_scroll_id"), str):
                self._open(answer["_scroll_id"], "scroll", _seconds(query.get("scroll") or body.get("scroll")))

    def _close(self, req: dict) -> list[tuple[str, bool]] | None:
        """DELETE of points in time or scrolls: (id, was it open); None for another request."""
        path, body = _segments(req), req["json"] if isinstance(req["json"], dict) else {}
        kind = {"point_in_time": "point in time", "scroll": "scroll"}.get(path[1] if len(path) > 1 else "")
        if path[0] != "_search" or kind is None:
            return None
        named = path[2] if len(path) > 2 else body.get("pit_id" if kind != "scroll" else "scroll_id", [])
        ids = named.split(",") if isinstance(named, str) else list(named)
        if ids == ["_all"]:
            ids = [i for i, c in self.contexts.items() if c["kind"] == kind]
        return [(i, self.contexts.pop(i, None) is not None) for i in ids]

    # -- requests no stub answered

    def answer(self, req: dict, serverless: str | None) -> Answer | str | None:
        """A request no stub answered; text says why the store does not either, None that it is not for the store."""
        path, method, query = _segments(req), req["method"], req["query"]
        if path[-1] == "_bulk" and method in ("POST", "PUT") and len(path) < 3:
            return self.bulk(req, [], serverless)
        if path[-2:] == ["_search", "point_in_time"] and len(path) == 3 and method == "POST":
            if "keep_alive" not in query:
                return _invalid("keep alive not specified")
            id = f"mockkit-pit-{next(self._ids)}"
            self._open(id, "point in time", _seconds(query["keep_alive"]))
            shards = {"total": 1, "successful": 1, "skipped": 0, "failed": 0}
            return 200, {"pit_id": id, "_shards": shards, "creation_time": int(self._now() * 1000)}
        if method == "DELETE" and (closed := self._close(req)) is not None:
            if path[1] == "scroll":  # ClearScrollResponse: 404 when nothing was freed
                freed = sum(was for _, was in closed)
                return 200 if freed else 404, {"succeeded": True, "num_freed": freed}
            return 200, {"pits": [{"successful": was, "pit_id": i} for i, was in closed]}
        if len(path) in (2, 3) and path[1] in ("_doc", "_create", "_update", "_source") and path[0][:1] != "_":
            return self._document(req, path[0], path[1], path[2] if len(path) == 3 else None)
        return None

    def _document(self, req: dict, index: str, api: str, id: str | None) -> Answer | str | None:
        method, meta = req["method"], req["query"]
        if method in ("GET", "HEAD") and api in ("_doc", "_source") and id is not None:
            old = self.docs.get((index, id))
            if old is None or old["source"] is None:
                return 404, {"_index": index, "_id": id, "found": False}
            if api == "_source":
                return 200, copy.deepcopy(old["source"])
            seen = {"_version": old["version"], "_seq_no": old["seq"], "_primary_term": old["term"], "found": True}
            return 200, {"_index": index, "_id": id, **seen, "_source": copy.deepcopy(old["source"])}
        if method == "DELETE" and api == "_doc" and id is not None:
            return self.write("delete", index, id, None, meta)
        if method not in ("POST", "PUT") or api == "_source" or not isinstance(req["json"], dict):
            return None
        if id is None and (api != "_doc" or method != "POST"):
            return None
        op = {"_create": "create", "_update": "update"}.get(api, meta.get("op_type", "index"))
        return self.write(op, index, id, req["json"], meta)


# --- OpenSearch Serverless ---------------------------------------------------------------------------------------


@cache
def _serverless() -> tuple[str, list[tuple[str, re.Pattern, bool]]]:
    """(source, [(method, path, only for search collections)]) from data/opensearch-serverless.json."""
    data = json.loads((Path(__file__).parent / "data" / "opensearch-serverless.json").read_text(encoding="utf-8"))
    rows = []
    for row in data["operations"] + data["added"]:
        method, path = row["operation"].split(" ", 1)
        rx = re.escape(path).replace(r"\{index\}", r"(?:_all|[^/_][^/]*)")  # an index name cannot start with _
        rows.append((method, re.compile(re.sub(r"\\\{\w+\\\}", "[^/]+", rx)), bool(row.get("search_only"))))
    return f"{data['source']}, read {data['read']}", rows


def _no_custom_id() -> Answer:
    # serverless-clients.html: a custom document ID outside search collections "will return an error"; the text is
    # the one users report (https://github.com/opensearch-project/opensearch-py/issues/600)
    reason = "Document ID is not supported in create/index operation request"
    return 400, error("illegal_argument_exception", reason, 400)


def _stored_script(value: Any) -> bool:
    if isinstance(value, dict):
        script = value.get("script")
        named = isinstance(script, dict) and "id" in script and "source" not in script
        return named or any(map(_stored_script, value.values()))
    return isinstance(value, list) and any(map(_stored_script, value))


def serverless_refusal(req: dict, collection: str) -> Answer | None:
    """The error for a call that OpenSearch Serverless does not support, None when it does. The list is AWS's page of
    supported operations; 404 is what users report for the others (opensearch-py issue 646), the body is mockkit's."""
    source, rows = _serverless()
    method, path = req["method"], "/" + req["_sig"]["path"].strip("/")
    found = [only for m, rx, only in rows if m == method and rx.fullmatch(path)]
    label = f"mockkit: OpenSearch Serverless does not support {method} {req['path']}"
    if not found:
        return 404, {"status": 404, "error": {"type": "not_supported", "reason": f"{label} ({source})"}}
    if all(found) and collection != "search":
        if "/_update/" in path:
            reason = f"{label} in a {collection} collection ({source})"
            return 400, error("illegal_argument_exception", reason, 400)
        return _no_custom_id()
    searches = path.endswith(("/_search", "/_msearch", "/_count")) or "/_explain/" in path
    if (searches and _stored_script(req["json"] if req["json"] is not None else req["ndjson"])) or (
        "/_update/" in path and isinstance(req["json"], dict) and "script" in req["json"]
    ):
        reason = "mockkit: OpenSearch Serverless runs inline scripts in searches and aggregations only"
        return 400, error("illegal_argument_exception", f"{reason} ({source})", 400)
    return None
