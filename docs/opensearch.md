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
| Scroll, point in time | one stub per page (`times: 1`), `match.json` on the id; the [store](#a-store-for-versions-and-points-in-time) checks that the id is open | works |
| Optimistic concurrency (`if_seq_no`) | the [store](#a-store-for-versions-and-points-in-time) | works, opt-in |
| SQL plugin (`jdbc`) and PPL | `/_plugins/_sql`, `/_plugins/_ppl` | works |
| SQL `format=csv/txt/raw`, `_cat/*` | `text` answer + `Content-Type` | works with any HTTP client; `opensearch-py` cannot decode `text/csv` (nor against a real cluster) |
| Errors (404, 409, 429, 403) | `error_stub(...)` | raise the client's own exceptions; opensearch-py retries 502, 503 and 504 by default, not 429 (set `retry_on_status=(429,)`) |
| Basic auth, API key, bearer | `match.headers` | works |
| SigV4 signing | `match.sigv4_service` (`es`, `aoss`) and `match.sigv4_region` | works, also presigned URLs; [verified](#verifying-the-signature) with test credentials |
| Sync and async clients (`opensearch-py`, `AsyncOpenSearch`) | the same stubs | works |
| APIs that Serverless does not have | `"opensearch": {"serverless": true}` | [refused](#opensearch-serverless) |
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

Leave the answer out and mockkit computes it: one item per action, in order, so no lost document hides behind a short
hand-written answer. `errors` names the actions that fail, by document id or by position from 0:

```python
osk.bulk_stub(errors={"mug": osk.error("mapper_parsing_exception", "failed to parse field [price]", 400)})
```

In a mock file the same stub is:

```json
{
  "http": [
    {
      "method": "POST",
      "path": "/_bulk",
      "bulk_errors": [
        {"id": "mug", "status": 400, "error": {"type": "mapper_parsing_exception", "reason": "failed to parse field [price]"}}
      ]
    }
  ]
}
```

`"at": 0` instead of `id` means the first action. An entry that fits no action fails the test. A stub that has `items`,
another status or `"errors": true` answers as written.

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

A stub with `sigv4_service` (and optionally `sigv4_region`) matches by the scope the request is signed for. Two keys of
the mock file (or arguments of `Kit`, `HttpMock` and the marker, where the argument wins) make it a real check:

```json
{
  "require_sigv4": "es",
  "sigv4_credentials": {"access_key": "AKIDEXAMPLE", "secret_key": "test-secret"},
  "http": [{"method": "POST", "path": "/products/_search", "json": {"hits": {"hits": []}}}]
}
```

| Key | Does |
|---|---|
| `sigv4_credentials` | Recomputes the signature for stubs with `sigv4_service`: a request that AWS would refuse matches nothing, and the "why" line names the cause. Test credentials only. In Python a tuple: `("AKIDEXAMPLE", "test-secret")`, with a third item for a session token |
| `require_sigv4` | Every HTTP request must be signed for this service (`es`, `aoss`, `s3`, ...). Another one gets a 403 and fails the test. Without credentials all but the access key and the signature is checked |

| Checked | Refused when | Source |
|---|---|---|
| Header | `Authorization` is not `AWS4-HMAC-SHA256 Credential=..., SignedHeaders=..., Signature=...`, whatever text it holds | [signed request][sr] |
| Presigned URL | the signature is not the one for this URL, `X-Amz-Expires` is not 1 to 604800, or that time has passed | [query parameters][qs] |
| Signed headers | `host` or an `x-amz-*` header that was sent is not in `SignedHeaders` | [signed request][sr] |
| Date | the day in the credential scope is not the day of `x-amz-date` (or `Date`); a header is older than 15 minutes | [troubleshooting][ts], [S3][s3] |
| Body | it does not have the hash in `x-amz-content-sha256`. `UNSIGNED-PAYLOAD` is taken except for `aoss`; for S3 also `STREAMING-...`, whose chunk signatures are not checked | [signed request][sr] |
| `aoss`, `s3` | the header `x-amz-content-sha256` is missing or not signed | [Serverless][sl] |
| Session token | the credentials have one and the request has none, or another | [signed request][sr] |

[sr]: https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv-create-signed-request.html
[qs]: https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sigv4-query-string-auth.html
[ts]: https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv-troubleshooting.html
[s3]: https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sig-v4-authenticating-requests.html
[sl]: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-clients.html#serverless-signing

A URL signed with Signature Version 2 (boto3 can make one for S3) is refused, and the reason names the way out:
`Config(signature_version="s3v4")`.

`kit.clock.advance(minutes=16)` makes a signature or presigned URL that the code kept too old, while one it makes
afterwards is fresh, with or without [`clock.frozen()`](flows.md#time): botocore, and `opensearch-py` with it, signs at the
clock's time. The first `kit.clock.set(...)` only chooses a date and ages nothing. A signer that does not use botocore keeps
the real time, so after `advance` its requests are too old.

Two things differ from the letter of the documentation, because real clients do them: an unsigned `x-amz-content-sha256` is
taken for services other than `aoss` and `s3` (`opensearch-py` before 3.2 sends it so), and a space in the query may be
signed as `+` (`opensearch-py`) or `%20`.

## A store for versions and points in time

Off by default. `"opensearch": {"store": true}` keeps the documents the code writes, each with `_seq_no`, `_primary_term`
and `_version`. Give documents to start with instead of `true`:

```json
{"opensearch": {"store": {"products": {"kettle": {"stock": 3}}}}, "http": []}
```

| Request | With the store |
|---|---|
| `PUT`/`POST _doc`, `_create`, `_update`, `DELETE _doc`, `_bulk` | kept; a stale `if_seq_no` / `if_primary_term` gets 409 `version_conflict_engine_exception`, `_create` on an existing id too |
| `GET`/`HEAD _doc`, `_source` | the document, or 404 |
| `_search` with a `pit` | refused with 404 unless the id was created, is not deleted and its `keep_alive` has not passed on `kit.clock`; 400 when the path names an index |
| `_search/scroll` | refused with 404 unless a search with this `_scroll_id` was answered and it was not cleared |
| `_search`, `_count`, `_msearch` hits | never: they come from stubs |

Stubs answer first; the store answers what no stub does (not the two refusals: they come before stubs). An id that a stub
hands out (`osk.pit("PIT1")`) counts as created. A request with `version`, `pipeline` or an update script is not answered,
and the failure says so.

## OpenSearch Serverless

`"opensearch": {"serverless": true}` refuses the APIs a collection does not have, before any stub: `/_scripts` (stored
scripts), `_refresh`, `_reindex`, `_search/scroll`, `_delete_by_query`, `_cluster`, `_nodes`, `GET /` and every other
operation that is not in AWS's list of
[supported operations](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-genref.html). The
list is data, with the date it was read: `src/mockkit/data/opensearch-serverless.json`. A search that names a stored script
is refused too. Name the collection type when it matters: in `"timeseries"` and `"vectorsearch"` a document cannot have your
own id, and `"timeseries"` takes no update by upsert.

```json
{
  "opensearch": {"serverless": "vectorsearch"},
  "require_sigv4": "aoss",
  "http": [{"method": "POST", "path": "/products/_search", "json": {"hits": {"hits": []}}}]
}
```

> [!NOTE]
> AWS does not document the error of an unsupported call. mockkit answers 404, which is what users
> [report](https://github.com/opensearch-project/opensearch-py/issues/646), with a body of its own: test the status, not
> the text.

## Fails when

- The client does not trust `ca_cert`: `SSLError`, and the request never reaches a stub.
- The client signs for `es` and the stub wants `aoss`, or the region differs: `match.sigv4_service: stub wants 'aoss', request has 'es'`.
- `require_sigv4` is on and a request is unsigned, forged or expired: `require_sigv4='es' refused it: ...` with the reason.
- The code calls an API that Serverless does not have, in Serverless mode: 404 whatever the stubs say.
- A `bulk_errors` entry fits no action of the request: `bulk_errors[0] fits no action`.
- A bulk action line or document differs from the stub's: `match.ndjson`.
- A stubbed `429` reaches the code at once with a default opensearch-py client (it retries only 502, 503, 504). If your client sets `retry_on_status=(429,)` and the `429` is the only answer, it retries, gets the same, and raises: give the error `times: 1` and a success after it.
