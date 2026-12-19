"""Product search on OpenSearch: find, bulk-index and ask in SQL, over plain HTTP or HTTPS."""

import os

from opensearchpy import OpenSearch, helpers


def _client() -> OpenSearch:
    url = os.environ["SEARCH_URL"]
    ca = os.environ.get("SEARCH_CA")
    return OpenSearch(
        hosts=[url],
        use_ssl=url.startswith("https"),
        verify_certs=bool(ca),
        ca_certs=ca,
        max_retries=2,
        retry_on_status=(429, 503),
    )


def find(text: str) -> list[str]:
    """Names of the products that match the text, best first."""
    r = _client().search(index="products", body={"query": {"match": {"name": text}}, "size": 5})
    return [h["_source"]["name"] for h in r["hits"]["hits"]]


def index_products(products: dict[str, str]) -> int:
    """Index {id: name} in one bulk request; returns how many were indexed."""
    actions = [{"_index": "products", "_id": pid, "_source": {"name": name}} for pid, name in products.items()]
    ok, _ = helpers.bulk(_client(), actions)
    return int(ok)


def low_stock_names(limit: int) -> list[str]:
    """Names of products with fewer than `limit` in stock, asked in SQL."""
    r = _client().transport.perform_request(
        "POST", "/_plugins/_sql", body={"query": f"SELECT name FROM products WHERE qty < {limit}"}
    )
    return [row[0] for row in r["datarows"]]
