"""mockkit openapi SPEC -o FILE | mockkit check FILE [--spec SPEC] | mockkit fake SCHEMA --count N --cache FILE
mockkit schema"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import openapi
from .spec import MockError, load


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mockkit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("openapi", help="write HTTP stubs for every operation of an OpenAPI document")
    g.add_argument("spec")
    g.add_argument("-o", "--out", required=True)
    g.add_argument("--seed", type=int, default=0)
    c = sub.add_parser("check", help="check a mock file: keys, and its HTTP stubs against the contract")
    c.add_argument("file")
    c.add_argument("--spec", help="OpenAPI document (default: the file's `openapi` key)")
    f = sub.add_parser("fake", help="realistic records from an OpenAI model, cached in a JSON file")
    f.add_argument("schema", help="JSON Schema file, or OpenAPI document with --pointer")
    f.add_argument("--pointer", help="e.g. '#/components/schemas/Item'")
    f.add_argument("--count", type=int, default=5)
    f.add_argument("--cache", required=True)
    f.add_argument("--hint", default="")
    f.add_argument("--model")
    f.add_argument("--refresh", action="store_true")
    sub.add_parser("schema", help="print the JSON Schema of mock files (for editors)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "schema":
            print((Path(__file__).parent / "schema" / "mock-file.schema.json").read_text(encoding="utf-8"), end="")
        elif a.cmd == "openapi":
            spec = openapi.load_spec(a.spec)
            out = Path(a.out)
            rel = os.path.relpath(Path(a.spec).resolve(), out.resolve().parent)
            stubs = openapi.entries(spec, a.seed)
            out.write_text(json.dumps({"openapi": rel, "http": stubs}, indent=1, ensure_ascii=False) + "\n")
            print(f"{out}: {len(stubs)} stubs")
        elif a.cmd == "check":
            from .aws import AwsMock

            doc: dict = load(a.file)
            AwsMock(doc.get("aws", []))  # AWS stubs: botocore model checks (raises MockError -> exit 2)
            spec_path = a.spec or (doc.get("openapi") and str(Path(a.file).parent / str(doc["openapi"])))
            problems = openapi.check(openapi.load_spec(spec_path), doc.get("http", [])) if spec_path else []
            print("\n".join(problems) or f"{a.file}: ok")
            return 1 if problems else 0
        else:
            from .llm import fake

            src = openapi.load_spec(a.schema)
            schema = openapi.schema_at(src, a.pointer) if a.pointer else src
            recs = fake(schema, a.count, a.cache, a.hint, a.model, a.refresh)
            print(f"{a.cache}: {len(recs)} records")
    except MockError as e:
        print(f"mockkit: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
