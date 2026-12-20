# OpenSearch

mockkit answers OpenSearch in three ways: the REST API on a real local server (any client), the AWS control plane
through botocore (managed domains, Serverless, Ingestion), and ready-made response shapes in `mockkit.opensearch`.
Every row below is a test in [`tests/test_opensearch.py`](../tests/test_opensearch.py).

## Which protocol works

| Protocol or API | How | Status |
|---|---|---|
| REST + JSON: search, count, get, index, delete, cluster health, `GET /` | HTTP stub, `json` | works |
| `HEAD` (index exists) | HTTP stub, status 200 / 404 | works |
| NDJSON bodies: `_bulk`, `_msearch` | `match.ndjson`, line by line | works (plain and gzip) |
| Scroll, point in time | one stub per page (`times: 1`), `match.json` on the id | works |
| SQL plugin (`jdbc`) and PPL | `/_plugins/_sql`, `/_plugins/_ppl` | works |
| SQL `format=csv/txt/raw`, `_cat/*` | `text` answer + `Content-Type` | works with any HTTP client; `opensearch-py` cannot decode `text/csv` (nor against a real cluster) |
| Errors (404, 409, 429, 403) | `error_stub(...)` | raise the client's own exceptions; opensearch-py retries 502, 503 and 504 by default, not 429 (set `retry_on_status=(429,)`) |
| Basic auth, API key, bearer | `match.headers` | works |
| SigV4 signing | `match.sigv4_service` (`es`, `aoss`) and `match.sigv4_region` | works, also presigned URLs |
| Sync and async clients (`opensearch-py`, `AsyncOpenSearch`) | the same stubs | works |
| Managed domains, Serverless, Ingestion (control plane) | AWS stubs for `opensearch`, `opensearchserverless`, `osis`, checked against botocore's models | works; all 96 operations of `opensearch` are walked ([services](services.md)) |
| Other languages (Java, Go, JS, .NET clients) | point them at `mockkit.url` | untested here; it is plain HTTP |
| HTTPS / TLS | `tls=True`, certificate checking stays on | works with `opensearch-py` (sync, async, SigV4), `requests`, `httpx`, `urllib3` |
| Transport protocol (port 9300), gRPC, CBOR / SMILE bodies, client certificates (mTLS) | | not supported |

## Answers with the right shape

`mockkit.opensearch` returns the dicts a cluster sends, so a stub does not repeat 20 lines of `_shards` and `took`.

```python
from mockkit import HttpMock
from mockkit import opensearch as osk

hits = [osk.hit("products", "1", {"name": "Kettle"}, 1.5)]
stubs = [
    osk.search_stub("products", osk.search(hits, total=42), json={"query": {"match": {"name": "kettle"}}}),
    osk.error_stub("GET", "/nope/_doc/1", osk.index_not_found("nope")),
]
with HttpMock(stubs) as m:
    ...  # point the client at m.url
```

| Body | Functions |
|---|---|
| Search | `search`, `hit`, `scroll_pages`, `msearch`, `count`, `pit` |
| Documents | `doc`, `written`, `bulk`, `bulk_item`, `acknowledged` |
| Cluster | `info`, `cluster_health` |
| Errors | `error`, `index_not_found`, `version_conflict`, `rejected`, `security_exception` |
| SQL, PPL, text | `sql`, `ppl`, `csv_text`, `cat_text` |
| Stubs | `stub`, `search_stub`, `bulk_stub`, `error_stub`, `sql_stub`, `ppl_stub`, `to_json` (a mock file's text) |

## HTTPS and TLS

`@pytest.mark.mockkit(tls=True, env={"SEARCH_URL": "{url}", "SEARCH_CA": "{ca}"})` (or `HttpMock(tls=True)`) serves
HTTPS on `127.0.0.1`. The certificate covers `127.0.0.1` and `localhost` and is signed by a CA made for this server;
`{ca}` / `mockkit.http.ca_cert` is that CA's PEM file, removed when the server stops. Give it to the client, and
certificate checking stays on, as in production:

```python
client = OpenSearch(hosts=[url], use_ssl=True, verify_certs=True, ca_certs=ca_cert)
```

A client that does not trust the CA fails the handshake (`SSLError`) before any stub is asked. Do not turn
`verify_certs` off to get a test green: that hides the bug the test is for. mTLS (a client certificate) is not asked for.

## `_bulk` and `_msearch`

The body is lines of JSON, not one document. mockkit reads it into `req.ndjson` and `match.ndjson` compares it
line by line (the same partial rules as `json`; `$unordered`, `$regex` and `$exists` work):

```python
osk.bulk_stub(
    osk.bulk(osk.bulk_item("index", "products", "kettle")),
    ndjson=[{"index": {"_index": "products", "_id": "kettle"}}, {"name": "Kettle"}],
)
```

A request with a different document line gets no answer, and the failure names the part:
`match.ndjson: ...`. A body that is one JSON value stays in `json`; `ndjson` is `None` for it.

## As Given / When / Then

The same stubs read well as [stories](writing-stories.md): the stub file is named after the business fact, the test
is three plain steps, and the [living document](stories.md#product-search) lists them for QA.

```python
def test_shopper_finds_products_by_name(story):
    story.given("two products match 'kettle'", stub="search/two_kettles_match")
    names = story.when("the shopper searches for 'kettle'", shop_search.find, "kettle")
    with story.then("both products are listed, best match first"):
        assert names.value == ["Kettle 1.7 L", "Travel kettle"]
```

Five stories (search, a busy cluster that is retried, bulk indexing, SQL, search over HTTPS with certificate checking):
[`examples/stories/test_search.py`](../examples/stories/test_search.py); the code under test is
[`examples/howto/shop_search.py`](../examples/howto/shop_search.py).

## Verifying the signature

A stub with `sigv4_service` (and optionally `sigv4_region`) matches by the scope the request is signed for. Give the mock
the test credentials and it also recomputes the signature: `HttpMock(stubs, sigv4_credentials=("AKID", "secret"))` or
`Kit(sigv4_credentials=...)`. A request signed with another secret or access key, with a changed path, query or
body, or dated more than 15 minutes ago, then matches nothing, and the "why" line names the cause.
`require_sigv4="aoss"` (on `HttpMock` or `Kit`) makes every request that is unsigned, signed for another service or
badly signed get a 403 and fail the test. Not verified: presigned URLs (signature in the query string). The clock of the
age check is the wall clock, not `kit.clock`.

## Fails when

- The client does not trust `ca_cert`: `SSLError`, and the request never reaches a stub.
- The client signs for `es` and the stub wants `aoss`, or the region differs: `match.sigv4_service: stub wants 'aoss', request has 'es'`.
- A bulk action line or document differs from the stub's: `match.ndjson`.
- A stubbed `429` reaches the code at once with a default opensearch-py client (it retries only 502, 503, 504). If your client sets `retry_on_status=(429,)` and the `429` is the only answer, it retries, gets the same, and raises: give the error `times: 1` and a success after it.
