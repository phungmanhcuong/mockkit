"""mockkit: JSON files in, AWS and HTTP responses out."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .aws import AwsMock, write_recording
from .http import HttpMock
from .spec import MockError, load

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
        self.aws.add(doc.get("aws", []))
        self.http.add(doc.get("http", []))
        if doc.get("openapi"):
            from . import openapi

            problems = openapi.check(openapi.load_spec(p.parent / doc["openapi"]), doc.get("http", []))
            if problems:
                raise MockError("mock file breaks its contract:\n" + "\n".join(problems))
        return doc

    @property
    def url(self) -> str:
        return self.http.url

    def __enter__(self) -> Kit:
        self.aws.__enter__()
        if self.http.entries:
            self.http.start()
        return self

    def __exit__(self, exc_type: Any, *rest: Any) -> None:
        self.aws.__exit__(exc_type, *rest)
        self.http.stop()
        if self.record:
            if self.files:
                write_recording(self.files[0], self.aws.recorded)
            return
        if exc_type is None and self.strict:
            self.verify()

    def verify(self) -> None:
        problems = [f"unused stub {s}" for s in self.aws.unused() + self.http.unused()]
        problems += [f"no stub matched HTTP {r['method']} {r['path']} query={r['query']}" for r in self.http.unmatched]
        if problems:
            raise MockError("\n".join(problems))
