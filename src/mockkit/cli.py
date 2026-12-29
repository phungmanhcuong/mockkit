"""mockkit openapi SPEC -o FILE | mockkit check FILE [--spec SPEC] | mockkit fake SCHEMA --count N --cache FILE
mockkit schema | mockkit render FILE [--value status=paid]
mockkit scan PATH... | mockkit fmt PATH... [--check]"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import openapi
from .spec import MockError, load, peek, read_file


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
    r = sub.add_parser("render", help="print the JSON a .jsonnet file evaluates to")
    r.add_argument("file")
    for p in (c, r):
        p.add_argument(
            "--value",
            action="append",
            default=[],
            metavar="NAME=VALUE",
            help="an argument of a Jsonnet file that is a function: JSON if it can be read as JSON, else text",
        )
    f = sub.add_parser("fake", help="realistic records from an OpenAI model, cached in a JSON file")
    f.add_argument("schema", help="JSON Schema file, or OpenAPI document with --pointer")
    f.add_argument("--pointer", help="e.g. '#/components/schemas/Item'")
    f.add_argument("--count", type=int, default=5)
    f.add_argument("--cache", required=True)
    f.add_argument("--hint", default="")
    f.add_argument("--model")
    f.add_argument("--refresh", action="store_true")
    sc = sub.add_parser("schema", help="print the JSON Schema of mock files (for editors)")
    sc.add_argument("--cases", action="store_true", help="the schema of *.cases.json files instead")
    m = sub.add_parser("fmt", help="write mock files on fewer lines (what fits on a line stays on it), same content")
    m.add_argument("paths", nargs="+", help="files, or folders: every mock file and *.cases.json in them")
    m.add_argument("--check", action="store_true", help="write nothing; exit code 1 when a file would change")
    s = sub.add_parser(
        "scan", help="where to test code that has no tests, and what to mock there (reads, never runs it)"
    )
    s.add_argument("paths", nargs="+")
    s.add_argument("--all", action="store_true", help="every function, not the 5 most rewarding of each kind")
    d = sub.add_parser("doctor", help="list the recordings under PATH (default .) by age, oldest first")
    d.add_argument("path", nargs="?", default=".")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "schema":
            name = "cases-file" if a.cases else "mock-file"
            print((Path(__file__).parent / "schema" / f"{name}.schema.json").read_text(encoding="utf-8"), end="")
        elif a.cmd == "fmt":
            from .fmt import run

            lines, changed = run([Path(p) for p in a.paths], a.check)
            print("\n".join(lines))
            return 1 if a.check and changed else 0
        elif a.cmd == "scan":
            from .scan import report

            print(report([Path(p) for p in a.paths], 10**6 if a.all else 5))
        elif a.cmd == "doctor":
            print(_doctor(Path(a.path)))
        elif a.cmd == "render":
            try:
                print(json.dumps(read_file(Path(a.file), _values(a.value)), indent=2, ensure_ascii=False))
            except (OSError, ValueError) as e:
                raise MockError(f"{a.file}: {e}") from None
        elif a.cmd == "openapi":
            spec = openapi.load_spec(a.spec)
            out = Path(a.out)
            rel = os.path.relpath(Path(a.spec).resolve(), out.resolve().parent)
            stubs = openapi.entries(spec, a.seed)
            out.write_text(json.dumps({"openapi": rel, "http": stubs}, indent=1, ensure_ascii=False) + "\n")
            print(f"{out}: {len(stubs)} stubs")
        elif a.cmd == "check":
            from .aws import AwsMock

            doc: dict = load(a.file, values=_values(a.value))
            notes = AwsMock(doc.get("aws", [])).notes  # botocore model checks (raises MockError -> exit 2)
            stubs = doc.get("http", [])
            if a.spec:
                problems = openapi.check(openapi.load_spec(a.spec), stubs)
            else:
                found = openapi.contracts(doc, Path(a.file).parent)
                problems = [p for spec, at in found for p in openapi.check(spec, [stubs[i] for i in at])]
            print("\n".join([*(f"note: {n}" for n in notes), *(problems or [f"{a.file}: ok"])]))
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


def _values(given: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for text in given:
        name, eq, value = text.partition("=")
        if not name or not eq:
            raise MockError(f"--value is written name=value, got {text!r}")
        try:
            out[name] = json.loads(value)
        except ValueError:
            out[name] = value
    return out


def _doctor(root: Path) -> str:
    """One line per mock file that has AWS stubs: its recording date, age, botocore (recorded -> installed) and
    Regions. A file without the `recorded` header was written by hand or by an older mockkit."""
    from datetime import date

    import botocore

    from .age import doubts

    rows = []
    for f in sorted([*root.rglob("*.json"), *root.rglob("*.jsonnet")]):
        doc = peek(f)
        if not doc.get("aws") or not isinstance(doc["aws"], list):
            continue
        head = doc.get("recorded")
        if not isinstance(head, dict) or "date" not in head:
            rows.append((date.max, f"{f}: no recording header, age unknown (hand-written or recorded before 0.11)"))
            continue
        try:
            when = date.fromisoformat(str(head["date"]))
        except ValueError:
            rows.append((date.max, f"{f}: unreadable date {head['date']!r}"))
            continue
        age = (date.today() - when).days
        regions = ",".join(head.get("regions", [])) or "-"
        note = "" if head.get("botocore") == botocore.__version__ else " (a different botocore is installed)"
        line = f"{f}: {when} ({age} days) botocore {head.get('botocore', '?')} -> {botocore.__version__}{note}"
        why = "".join(f"; record again: {w}" for w in doubts(head))
        rows.append((when, f"{line}; Regions {regions}{why}"))
    rows.sort(key=lambda r: r[0])
    return "\n".join(r[1] for r in rows) or f"{root}: no mock files with AWS stubs"


if __name__ == "__main__":
    raise SystemExit(main())
