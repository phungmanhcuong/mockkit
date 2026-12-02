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

    def __init__(self, *files: str | Path, base: str | Path = ".", record: bool = False, strict: bool = True):
        self.base, self.record, self.strict = Path(base), record, strict
        self.aws = AwsMock(record=record)
        self.http = HttpMock()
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
        self.aws.__enter__()
        try:
            if self.http.entries:
                self.http.start()
        except BaseException:
            self.aws.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type: Any, *rest: Any) -> None:
        self.aws.__exit__(exc_type, *rest)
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

    def verify(self) -> None:
        problems = [f"unused stub {s}" for s in self.aws.unused() + self.http.unused()]
        problems += [f"no stub matched HTTP {r['method']} {r['path']} query={r['query']}" for r in self.http.unmatched]
        problems += [f"request {v}" for v in self.http.contract_violations]
        if problems:
            raise MockError("\n".join(problems))
