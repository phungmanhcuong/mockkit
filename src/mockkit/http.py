"""HTTP stubs served by pytest-httpserver (a real Werkzeug server on 127.0.0.1), so any client library works
unchanged: requests, httpx, urllib3, opensearch-py. mockkit adds only the JSON matching rules on top."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from typing import Any

from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

from .spec import available, matches, prepare, unused

SIGV4_SCOPE = re.compile(r"Credential=[^/]+/[0-9]{8}/([^/]+)/([^/]+)/aws4_request")


def path_regex(template: str) -> re.Pattern:
    """`/users/{id}` -> regex with a named group per placeholder; a concrete path matches only itself."""
    parts = re.split(r"(\{[^/{}]+\})", template)
    rx = "".join(f"(?P<{p[1:-1]}>[^/]+)" if p.startswith("{") else re.escape(p) for p in parts)
    return re.compile(rx + "$")


class HttpMock:
    def __init__(self, entries: list[dict] | None = None):
        self.entries: list[dict] = []
        self.calls: list[dict] = []
        self.unmatched: list[dict] = []
        self._lock = threading.Lock()
        self._server: HTTPServer | None = None
        self.add(entries or [])

    def add(self, entries: list[dict]) -> None:
        n = len(self.entries)
        for i, e in enumerate(entries):
            prepare(e, "http", f"inline#http[{n + i}]")
            e["_rx"] = path_regex(e["path"])
            self.entries.append(e)

    @property
    def url(self) -> str:
        if self._server is None:
            self.start()
        assert self._server is not None
        return self._server.url_for("").rstrip("/")

    def start(self) -> HttpMock:
        self._server = HTTPServer(host="127.0.0.1", port=0, threaded=True)
        self._server.expect_request(re.compile(".*")).respond_with_handler(self._handle)
        self._server.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.clear()
            self._server.stop()
            self._server = None

    def __enter__(self) -> HttpMock:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def unused(self) -> list[str]:
        return unused(self.entries)

    def _handle(self, r: Request) -> Response:
        raw = r.get_data()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        query = {k: v[0] if len(v) == 1 else v for k, v in r.args.lists()}
        req = {
            "method": r.method,
            "path": r.path,
            "query": query,
            "json": body,
            "headers": {k.lower(): v for k, v in r.headers.items()},
            "body": raw.decode("utf-8", "replace"),
        }
        hit = None
        with self._lock:
            self.calls.append(req)
            for e in self.entries:
                if (
                    e.get("method", "GET").upper() == r.method
                    and e["_rx"].match(r.path)
                    and available(e)
                    and self._match(e, req)
                ):
                    e["_used"] += 1
                    hit = e
                    break
            if hit is None:
                self.unmatched.append(req)
        if hit is None:
            return Response(
                json.dumps(
                    {
                        "mockkit": "no stub matched",
                        "method": r.method,
                        "path": r.path,
                        "stubs": [f"{e['_src']}: {e.get('method', 'GET')} {e['path']}" for e in self.entries],
                    }
                ),
                status=501,
                content_type="application/json",
            )
        if hit.get("delay"):
            time.sleep(float(hit["delay"]))
        headers = dict(hit.get("headers", {}))
        if "json" in hit:
            data = json.dumps(hit["json"]).encode()
            headers.setdefault("Content-Type", "application/json")
        elif "body_b64" in hit:
            data = base64.b64decode(hit["body_b64"])
        else:
            data = str(hit.get("text", "")).encode()
            headers.setdefault("Content-Type", "text/plain; charset=utf-8")
        return Response(data, status=int(hit.get("status", 200)), headers=headers)

    @staticmethod
    def _match(e: dict, req: dict) -> bool:
        m = e.get("match", {})
        heads = {k.lower(): v for k, v in m.get("headers", {}).items()}
        if "sigv4_service" in m:
            scope = SIGV4_SCOPE.search(req["headers"].get("authorization", ""))
            if not scope or scope.group(2) != m["sigv4_service"]:
                return False
        return (
            matches(m.get("query", {}), req["query"])
            and matches(heads, req["headers"])
            and ("json" not in m or matches(m["json"], req["json"]))
            and ("body_contains" not in m or m["body_contains"] in req["body"])
        )
