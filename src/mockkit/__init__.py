"""mockkit: JSON files in, AWS and HTTP responses out."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .aws import AwsMock, write_recording
from .http import HttpMock
from .spec import MockError, load, prepare_doc

__all__ = ["Kit", "AwsMock", "HttpMock", "MockError", "load"]


class Kit:
    """AWS stubs + HTTP server from one or more mock files. On exit: unused stubs and unmatched calls fail."""

    def __init__(
        self,
        *files: str | Path,
        base: str | Path = ".",
        record: bool = False,
        strict: bool = True,
        moto: tuple[str, ...] | list[str] = (),
    ):
        if record and moto:
            raise MockError("record mode writes real answers; do not combine it with moto")
        if isinstance(moto, str):
            raise MockError(f"moto takes a list of services, e.g. moto=[{moto!r}]")
        self.base, self.record, self.strict = Path(base), record, strict
        self.moto, self._moto = tuple(moto), None
        self.aws = AwsMock(record=record)
        self.aws.moto = self.moto
        self.http = HttpMock()
        self.memory = self.http.memory = self.aws.memory  # one memory for AWS and HTTP stubs
        self.files: list[Path] = []
        for f in files:
            self.load(f)

    def load(self, file: str | Path) -> dict:
        p = self.base / file
        doc = load(p)
        self.files.append(p)
        return self._add(doc, p.parent)

    def load_doc(self, doc: dict, name: str = "inline") -> dict:
        """Add a mock document built in Python (same format and checks as a file)."""
        import copy

        return self._add(prepare_doc(copy.deepcopy(doc), name, self.base), self.base)

    def _add(self, doc: dict, folder: Path) -> dict:
        names = [e["name"] for e in self.aws.entries + self.http.entries if "name" in e]
        for e in doc.get("aws", []) + doc.get("http", []):
            if isinstance(e, dict) and "name" in e:
                if e["name"] in names:
                    raise MockError(f"two stubs are named {e['name']!r}; names must be unique in a test")
                names.append(e["name"])
        self.aws.add(doc.get("aws", []))
        self.http.add(doc.get("http", []))
        if doc.get("openapi"):
            from . import openapi

            spec = openapi.load_spec(folder / doc["openapi"])
            problems = openapi.check(spec, doc.get("http", []))
            if problems:
                raise MockError("mock file breaks its contract:\n" + "\n".join(problems))
            added = len(doc.get("http", []))
            for e in self.http.entries[len(self.http.entries) - added :]:
                e["_spec"] = spec  # requests answered by these stubs are checked against the contract too
        return doc

    @property
    def url(self) -> str:
        return self.http.url

    def __enter__(self) -> Kit:
        if self.record and len(self.files) > 1:
            raise MockError("record mode writes one file; load exactly one mock file per recorded test")
        if self.moto:
            from . import moto_backend

            self._moto = moto_backend.start(self.moto)
        self.aws.__enter__()
        try:
            if self.http.entries:
                self.http.start()
        except BaseException:
            self.aws.__exit__(None, None, None)
            self._stop_moto()
            raise
        return self

    def __exit__(self, exc_type: Any, *rest: Any) -> None:
        self.aws.__exit__(exc_type, *rest)
        self._stop_moto()
        try:
            self.http.raise_handler_errors()
        finally:
            self.http.stop()
        if self.record:
            if self.files and exc_type is None:  # a failed run must not overwrite a committed file
                write_recording(self.files[0], self.aws.recorded)
            return
        if exc_type is None and self.strict:
            self.verify()

    def _stop_moto(self) -> None:
        if self._moto is not None:
            self._moto.stop()
            self._moto = None

    def table(
        self, name: str, *items: dict, key: str = "pk", sort: str | None = None, region: str | None = None
    ) -> Any:
        """With moto: create a DynamoDB table holding these items; returns the boto3 Table."""
        self._needs_moto("dynamodb")
        from . import moto_backend

        return moto_backend.table(name, items, key, sort, region)

    def queue(self, name: str, region: str | None = None) -> str:
        """With moto: create an SQS queue and return its URL."""
        self._needs_moto("sqs")
        from . import moto_backend

        return moto_backend.queue(name, region)

    def _paste(self, r: dict) -> str:
        known = any(
            e.get("method", "GET").upper() == r["method"] and e["_rx"].fullmatch(r["path"]) for e in self.http.entries
        )
        if known:
            return ""
        from . import paste

        return "\n" + paste.text("http", paste.http_stub(r["method"], r["path"], r["query"], r["json"]))

    def bucket(self, name: str, region: str | None = None) -> str:
        """With moto: create an S3 bucket and return its name."""
        self._needs_moto("s3")
        from . import moto_backend

        return moto_backend.bucket(name, region)

    def topic(self, name: str, region: str | None = None) -> str:
        """With moto: create an SNS topic and return its ARN."""
        self._needs_moto("sns")
        from . import moto_backend

        return moto_backend.topic(name, region)

    def _needs_moto(self, service: str) -> None:
        if self._moto is None or service not in self.moto:
            raise MockError(f"this needs moto for {service}: @pytest.mark.mockkit(moto=[{service!r}])")

    def verify(self) -> None:
        problems = [f"unused stub {s}" for s in self.aws.unused() + self.http.unused()]
        problems += [
            f"no stub matched HTTP {r['method']} {r['path']} query={r['query']}" + self._paste(r)
            for r in self.http.unmatched
        ]
        problems += [f"request {v}" for v in self.http.contract_violations]
        if problems:
            raise MockError("\n".join(problems))
