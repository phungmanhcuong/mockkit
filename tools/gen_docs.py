"""Generate the parts of the docs that must match tested code and measured data:

  docs/cookbook.md                      every recipe cut from examples/howto (stub file, test, code under test)
  docs/assets/comparison-{light,dark}.svg  planted bugs caught per tool, from docs/data/head_to_head.tsv
  docs/limits.md                        every AWS limit mockkit checks, from src/mockkit/data/limits.json

Run `uv run python tools/gen_docs.py`; tests/test_docs.py fails when the committed files differ from the output.
"""

from __future__ import annotations

import ast
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
HOWTO = ROOT / "examples" / "howto"
DOCS = ROOT / "docs"

# id, group, title, when to use it, code under test (functions), stub files, tests, the planted bug its test caught
RECIPES = [
    (
        "dynamo-item",
        "DynamoDB",
        "Return an item",
        "Your code reads one item and you test what it does with it.",
        ["get_stock"],
        ["01_stock_found.json"],
        ["test_howto.py::test_get_stock"],
        "The key is built without the `SKU#` prefix: no stub matches.",
    ),
    (
        "dynamo-missing",
        "DynamoDB",
        "No item found",
        "The record may not exist; DynamoDB then returns no `Item` key.",
        ["get_stock"],
        ["02_stock_missing.json"],
        ["test_howto.py::test_get_stock_unknown_sku"],
        "The code returns `0` instead of `None` for a missing item.",
    ),
    (
        "dynamo-condition",
        "DynamoDB",
        "Conditional write fails",
        "A write carries a business rule in `ConditionExpression`. Match the condition, so the test fails if it is dropped.",
        ["reserve"],
        ["03_reserve_out_of_stock.json"],
        ["test_howto.py::test_reserve_more_than_in_stock"],
        "The condition changes from `qty >= :n` to `qty > :n`.",
    ),
    (
        "dynamo-locking",
        "DynamoDB",
        "Optimistic locking with ALL_OLD",
        "On a lost race the error carries the stored item; put it under `error.extra`.",
        ["restock"],
        ["20_restock_conflict.json"],
        ["test_cookbook.py::test_restock_lost_the_race_reports_the_stored_version"],
        "The code stops sending `ReturnValuesOnConditionCheckFailure`.",
    ),
    (
        "dynamo-pages",
        "DynamoDB",
        "Pagination",
        "`times: 1` and `$exists` serve page 2 only when the code sends `ExclusiveStartKey`.",
        ["all_skus"],
        ["04_scan_two_pages.json"],
        ["test_howto.py::test_all_skus_reads_every_page"],
        "The code reads only the first page.",
    ),
    (
        "dynamo-retry",
        "DynamoDB",
        "Throttled once, then retried",
        "A stubbed error goes through botocore's own retry decision: throttle then success ends in success after two calls.",
        ["get_stock"],
        ["28_throttle_then_item.json"],
        ["test_cookbook.py::test_a_throttled_read_is_retried_by_botocore"],
        "The client turns retries off (`total_max_attempts: 1`).",
    ),
    (
        "dynamo-throttle",
        "DynamoDB",
        "An error that keeps coming",
        "Any modeled error code; a throttle that never stops reaches the caller after botocore's retries.",
        ["get_stock"],
        ["21_throttled.json"],
        ["test_cookbook.py::test_throttling_reaches_the_caller"],
        None,
    ),
    (
        "dynamo-async",
        "DynamoDB",
        "Async client (aiobotocore, aioboto3)",
        "The same stub file answers an async client. Stubbed errors on async clients are raised without the retry step.",
        ["get_stock_async"],
        ["29_async_stock.json"],
        ["test_cookbook.py::test_async_client"],
        "The async code builds the key without the `SKU#` prefix.",
    ),
    (
        "lambda-result",
        "Lambda",
        "Result and function error",
        "`Payload` is written as JSON. A handler that raised returns status 200 with `FunctionError`, not an exception.",
        ["price_with_tax"],
        ["05_tax_lambda.json"],
        ["test_howto.py::test_price_with_tax", "test_howto.py::test_price_with_tax_function_error"],
        "The code ignores `FunctionError` and returns the error payload as a price.",
    ),
    (
        "lambda-async",
        "Lambda",
        "Fire-and-forget invoke",
        "`InvocationType=Event`: status 202 and an empty payload.",
        ["notify_low_stock"],
        ["22_notify_async.json"],
        ["test_cookbook.py::test_low_stock_notification_is_fire_and_forget"],
        'The code drops `InvocationType="Event"` and calls synchronously.',
    ),
    (
        "textract-sync",
        "Textract",
        "Analyze a document",
        "`from_document` builds the response from a real .docx or PDF with aws-textract-simulator.",
        ["invoice_total"],
        ["06_invoice_textract.json"],
        ["test_howto.py::test_invoice_total"],
        "The code reads the wrong line (Subtotal instead of Total).",
    ),
    (
        "textract-job",
        "Textract",
        "Async job with result pages",
        "Start returns a `JobId`; Get serves the simulated pages, at most 1,000 blocks each, with `NextToken`.",
        ["scan_document_async"],
        ["23_textract_job.json"],
        ["test_cookbook.py::test_async_textract_reads_every_result_page"],
        "The code ignores `NextToken`.",
    ),
    (
        "http-retry",
        "HTTP APIs",
        "Retry after a 503",
        "Entries are tried in order and `times: 1` makes a sequence. Match the body and headers you depend on.",
        ["shipping_quote"],
        ["07_shipping_retry.json"],
        ["test_howto.py::test_shipping_quote_retries_once"],
        "The retry is removed, or the `X-Api-Key` header is not sent.",
    ),
    (
        "http-404-timeout",
        "HTTP APIs",
        "404 and a timeout",
        "`status` sets the code; `delay` holds the answer back so a short client timeout really fires.",
        ["track_parcel"],
        ["24_tracking.json"],
        ["test_cookbook.py::test_unknown_parcel_then_timeout"],
        "The code does not handle the 404.",
    ),
    (
        "http-fault",
        "HTTP APIs",
        "Connection reset by the server",
        "`fault: connection_reset` or `empty_response`; the client sees a `ConnectionError`, as in a real outage.",
        ["parcel_status_or_unknown", "track_parcel"],
        ["30_carrier_connection_reset.json"],
        ["test_cookbook.py::test_carrier_connection_reset_shows_unknown"],
        "The code does not catch `ConnectionError`.",
    ),
    (
        "http-template",
        "HTTP APIs",
        "Echo the request in the response",
        "`template: true` fills `{{path.x}}`, `{{query.x}}` and `{{json.a.b}}` from the request: one stub for every order.",
        ["create_label"],
        ["31_label_template.json"],
        ["test_cookbook.py::test_label_echoes_the_order"],
        "The code sends a changed order id, or the weight as a string.",
    ),
    (
        "http-exact",
        "HTTP APIs",
        "Exact request body",
        "`match.json_exact`: the body must be exactly this. `match.json` is a subset match.",
        ["create_label"],
        ["32_label_exact.json"],
        ["test_cookbook.py::test_label_request_is_exactly_this"],
        "The code adds a field to the body.",
    ),
    (
        "http-openapi",
        "HTTP APIs",
        "Stubs from an OpenAPI contract",
        "`mockkit openapi` writes one stub per operation; the `openapi` key re-checks the file on every load.",
        ["shipping_quote"],
        ["09_shipping_from_contract.json", "specs/shipping.yaml"],
        [
            "test_howto.py::test_shipping_quote_from_the_contract",
            "test_howto.py::test_a_stub_that_breaks_the_contract_fails_at_load",
        ],
        "A stub sends a value the contract does not allow: the file fails to load.",
    ),
    (
        "http-contract-request",
        "HTTP APIs",
        "Requests checked against the contract",
        "With an `openapi` key the request your code sends is checked too (query parameters and JSON body).",
        ["create_label"],
        ["33_label_contract.json", "specs/carrier_labels.yaml"],
        ["test_cookbook.py::test_label_request_and_response_follow_the_contract"],
        "The code sends `weight_g` as a string, or a field the contract does not allow.",
    ),
    (
        "os-search",
        "OpenSearch",
        "Search with a shared response",
        "Keep the full response in one shared file; each test merges in only its hits (`response_file` + `merge`).",
        ["search_products"],
        ["08_search.json", "shared/search_base.json"],
        ["test_howto.py::test_search_products"],
        "The code queries the wrong index.",
    ),
    (
        "os-bulk",
        "OpenSearch",
        "Bulk indexing (gzip)",
        "`_bulk` bodies are NDJSON, often gzip-compressed; mockkit unzips them. Match a piece with `body_contains`.",
        ["index_products"],
        ["25_bulk_index.json"],
        ["test_cookbook.py::test_bulk_index_products"],
        "The documents get the wrong `_id`.",
    ),
    (
        "os-serverless",
        "OpenSearch",
        "Serverless signing (aoss)",
        "Managed domains sign with `es`, Serverless with `aoss`; `match.sigv4_service` answers only the right one.",
        ["search_products_signed"],
        ["26_search_serverless.json"],
        ["test_cookbook.py::test_serverless_search_is_signed_for_aoss"],
        "The client signs with `es`.",
    ),
    (
        "inline",
        "Organising tests",
        "Inline stub, no file",
        "A one-off case in a single test; same checks as a file.",
        [],
        [],
        ["test_howto.py::test_inline_stub_without_a_file"],
        None,
    ),
    (
        "module-default",
        "Organising tests",
        "Module default, test override",
        "A default answer for every test in a module; a test's own file is tried first.",
        [],
        ["27_module_default.json"],
        ["test_cookbook_module.py::test_uses_the_module_default", "test_cookbook_module.py::test_own_file_wins"],
        None,
    ),
    (
        "errors",
        "Organising tests",
        "Read the failure messages",
        "A wrong stub fails when it loads, with a hint; a call that matches nothing says where it differs.",
        [],
        [],
        [
            "test_howto.py::test_a_typo_in_a_stub_is_reported",
            "test_howto.py::test_a_call_that_matches_no_stub_explains_why",
        ],
        None,
    ),
    (
        "fake-data",
        "Test data",
        "Realistic records from OpenAI",
        "Generate once, validate against the schema, commit the cache file; tests read only the file. Here the OpenAI "
        "endpoint is an HttpMock. Not yet run against the real API.",
        [],
        [],
        ["test_cookbook.py::test_fake_records_are_generated_once_then_read_from_the_cache"],
        None,
    ),
]
GROUPS = ["DynamoDB", "Lambda", "Textract", "HTTP APIs", "OpenSearch", "Organising tests", "Test data"]


def functions(path: Path) -> dict[str, str]:
    src = path.read_text()
    lines = src.splitlines()
    out = {}
    for node in ast.parse(src).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = min([node.lineno] + [d.lineno for d in node.decorator_list]) - 1
            out[node.name] = "\n".join(lines[start : node.end_lineno])
    return out


def fence(text: str, lang: str) -> str:
    return f"```{lang}\n{text.rstrip()}\n```"


def cookbook() -> str:
    code = functions(HOWTO / "inventory.py")
    tests: dict[str, dict[str, str]] = {}
    out = [
        "<!-- Generated by tools/gen_docs.py from examples/howto. Do not edit by hand. -->",
        "# Cookbook",
        "",
        "Common cases as unit tests. Every block below is cut from [`examples/howto`](../examples/howto), where all",
        "these tests run in CI. **Fails when** names a bug that was planted in the example service and caught by",
        "that test.",
        "",
        "| Group | Recipes |",
        "|---|---|",
    ]
    for g in GROUPS:
        links = ", ".join(f"[{r[2]}](#{r[0]})" for r in RECIPES if r[1] == g)
        out.append(f"| {g} | {links} |")
    for g in GROUPS:
        out += ["", f"## {g}"]
        for rid, _, title, when, fns, stubs, test_ids, fails in (r for r in RECIPES if r[1] == g):
            out += ["", f'<a id="{rid}"></a>', "", f"### {title}", "", when]
            if fails:
                out += ["", f"> [!TIP]\n> **Fails when:** {fails}"]
            for s in stubs:
                path = HOWTO / ("mocks/" + s if s.endswith(".json") and "/" not in s else s)
                lang = "yaml" if s.endswith((".yaml", ".yml")) else "json"
                rel = path.relative_to(ROOT).as_posix()
                out += ["", f"**`{rel}`**", "", fence(path.read_text(), lang)]
            if test_ids:
                bodies = []
                for t in test_ids:
                    file, name = t.split("::")
                    tests.setdefault(file, functions(HOWTO / file))
                    bodies.append(tests[file][name])
                out += ["", "**Test**", "", fence("\n\n\n".join(bodies), "python")]
            if fns:
                out += [
                    "",
                    "<details><summary>Code under test</summary>",
                    "",
                    fence("\n\n\n".join(code[f] for f in fns), "python"),
                    "",
                    "</details>",
                ]
    return "\n".join(out) + "\n"


PALETTES = {
    "light": {
        "bg": "#ffffff",
        "text": "#1f2328",
        "muted": "#59636e",
        "grid": "#d1d9e0",
        "bar": "#8c959f",
        "hero": "#1a7f37",
        "miss": "#cf222e",
    },
    "dark": {
        "bg": "#0d1117",
        "text": "#e6edf3",
        "muted": "#9198a1",
        "grid": "#3d444d",
        "bar": "#656c76",
        "hero": "#3fb950",
        "miss": "#f85149",
    },
}


TOTAL_BUGS = 7  # planted across the 6 scenarios (the HTTP retry scenario has two)


def tool_rows() -> list[tuple[str, int, int]]:
    """(tool, caught, missed) from the measured TSV; the rest of TOTAL_BUGS was out of the tool's reach."""
    rows: dict[str, list[int]] = {}
    with open(DOCS / "data" / "head_to_head.tsv", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            t = rows.setdefault(r["tool"], [0, 0])
            if r["clean_run"].startswith("NOT INTERCEPTED"):
                continue
            caught, planted = (int(x) for x in r["planted_bugs_caught"].split("/"))
            t[0] += caught
            t[1] += planted - caught
    out = [(k, v[0], v[1]) for k, v in rows.items()]
    out.sort(key=lambda r: (-r[1], r[2], r[0]))
    return out


def chart(theme: str) -> str:
    p = PALETTES[theme]
    rows = tool_rows()
    w, left, bar_w, row_h, top = 820, 190, 350, 30, 64
    h = top + row_h * len(rows) + 64
    unit = bar_w / TOTAL_BUGS
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
        f'font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif">',
        f'<rect width="{w}" height="{h}" fill="{p["bg"]}"/>',
        f'<text x="20" y="28" font-size="16" font-weight="600" fill="{p["text"]}">'
        f"{TOTAL_BUGS} planted bugs, one service, 11 tools</text>",
        f'<text x="20" y="47" font-size="12" fill="{p["muted"]}">6 scenarios: DynamoDB item, conditional write, '
        f"pagination, Lambda error, HTTP retry, OpenSearch search</text>",
    ]
    for n in range(TOTAL_BUGS + 1):
        x = left + unit * n
        parts.append(
            f'<line x1="{x:.1f}" y1="{top - 6}" x2="{x:.1f}" y2="{h - 52}" stroke="{p["grid"]}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{x:.1f}" y="{h - 38}" font-size="11" text-anchor="middle" fill="{p["muted"]}">{n}</text>'
        )
    for i, (tool, caught, missed) in enumerate(rows):
        y = top + i * row_h
        hero = tool == "mockkit"
        parts.append(
            f'<text x="{left - 12}" y="{y + 15}" font-size="13" font-weight="{"600" if hero else "400"}" '
            f'text-anchor="end" fill="{p["text"]}">{tool}</text>'
        )
        if caught:
            parts.append(
                f'<rect x="{left}" y="{y + 3}" width="{unit * caught:.1f}" height="16" rx="2" '
                f'fill="{p["hero"] if hero else p["bar"]}"/>'
            )
        if missed:
            parts.append(
                f'<rect x="{left + unit * caught:.1f}" y="{y + 3}" width="{unit * missed:.1f}" height="16" '
                f'rx="2" fill="{p["miss"]}"/>'
            )
        out_of_reach = TOTAL_BUGS - caught - missed
        label = (
            f"{caught} caught"
            + (f" · {missed} missed" if missed else "")
            + (f" · {out_of_reach} out of reach" if out_of_reach else "")
        )
        parts.append(f'<text x="{left + bar_w + 14}" y="{y + 15}" font-size="12" fill="{p["muted"]}">{label}</text>')
    lx = left
    for color, text in ((p["hero"], "caught (mockkit)"), (p["bar"], "caught"), (p["miss"], "missed")):
        parts.append(f'<rect x="{lx}" y="{h - 22}" width="12" height="12" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{lx + 18}" y="{h - 12}" font-size="12" fill="{p["muted"]}">{text}</text>')
        lx += 18 + 6.5 * len(text) + 16
    parts.append(
        f'<text x="{lx:.0f}" y="{h - 12}" font-size="12" fill="{p["muted"]}">empty: not covered or not '
        f"intercepted</text>"
    )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


SCENARIOS = {
    "s1": "DynamoDB item",
    "s2": "Conditional write fails",
    "s3": "Pagination",
    "s4": "Lambda function error",
    "s5": "HTTP 503 then 200",
    "s6": "OpenSearch search",
}
BUGS = {
    "s1": "key built without the `SKU#` prefix",
    "s2": "condition `qty >= :n` changed to `qty > :n`",
    "s3": "only the first page read",
    "s4": "`FunctionError` ignored",
    "s5": "retry removed; `X-Api-Key` header not sent",
    "s6": "wrong index",
}


def comparison() -> str:
    with open(DOCS / "data" / "head_to_head.tsv", newline="") as f:
        data = list(csv.DictReader(f, delimiter="\t"))
    tools = list(dict.fromkeys(r["tool"] for r in data))
    cell = {(r["tool"], r["scenario"].split()[0]): r for r in data}

    def mark(r: dict | None) -> str:
        if r is None:
            return "—"
        if r["clean_run"].startswith("NOT INTERCEPTED"):
            return "🚫 not intercepted"
        caught, planted = r["planted_bugs_caught"].split("/")
        return ("✅ " if caught == planted else "⚠️ ") + f"{caught}/{planted}"

    out = [
        "<!-- Generated by tools/gen_docs.py from docs/data/head_to_head.tsv. Do not edit by hand. -->",
        "# Comparison",
        "",
        "One small service, six scenarios, the same planted bugs, eleven tools. Each tool's tests follow the usage its",
        "documentation shows; then each bug was planted in the service one at a time. A bug is **caught** when the",
        "tool's test fails.",
        "",
        '<p align="center">',
        "  <picture>",
        '    <source media="(prefers-color-scheme: dark)" srcset="assets/comparison-dark.svg">',
        '    <img alt="Bar chart: planted bugs caught per tool" src="assets/comparison-light.svg">',
        "  </picture>",
        "</p>",
        "",
        "> [!NOTE]",
        "> The scenarios mix AWS and HTTP because mockkit covers both. Many tools cover one side by design (moto and",
        "> Stubber are AWS-only; responses, pook and VCR are HTTP-only), so their empty bar segments are scope, not",
        "> failures. Red segments are real misses.",
        "",
        "## Planted bugs",
        "",
        "| Scenario | Bug planted in the service |",
        "|---|---|",
        *[f"| {SCENARIOS[k]} | {BUGS[k]} |" for k in SCENARIOS],
        "",
        "## Results",
        "",
        "| Tool | " + " | ".join(SCENARIOS.values()) + " |",
        "|---|" + "---|" * len(SCENARIOS),
        *[f"| {t} | " + " | ".join(mark(cell.get((t, k))) for k in SCENARIOS) + " |" for t in tools],
        "",
        "✅ all planted bugs caught · ⚠️ some missed · 🚫 the tool could not intercept the client the service uses ·",
        "— the tool does not cover this scenario.",
        "",
        "## Why tools missed bugs",
        "",
        "| Tool | Miss | Reason |",
        "|---|---|---|",
        "| placebo | key prefix, changed condition | it has no request matching: it answers whatever is sent |",
        "| moto | changed condition | it runs the real condition; the test data was not at the boundary |",
        "| pytest-recording | dropped `X-Api-Key` header | VCR's default request matching does not compare headers |",
        "| proxy_mock | dropped `X-Api-Key` header | the test configured no header rule |",
        "| responses | OpenSearch search | patches `requests` only; opensearch-py uses urllib3 |",
        "| respx | HTTP retry | patches `httpx` only; the service uses `requests` |",
        "| moto | Lambda (not run) | moto runs Lambda handlers in Docker, which this comparison did not use |",
        "",
        "## Size and speed",
        "",
        "Lines of test code and of data files per scenario, and seconds per test (setup + call + teardown):",
        "",
        "| Tool | Scenario | Test lines | Data lines | Seconds |",
        "|---|---|---:|---:|---:|",
        *[
            f"| {r['tool']} | {SCENARIOS[r['scenario'].split()[0]]} | {r['test_lines']} | {r['data_lines']} | "
            f"{r['seconds']} |"
            for r in data
            if not r["clean_run"].startswith("NOT INTERCEPTED")
        ],
        "",
        "mockkit's tests are the shortest; its JSON files are the largest part of a scenario. Tools that put the data",
        "in the test (Stubber, responses, pook) have no data files and longer tests.",
        "",
        "## Reproduce",
        "",
        "The comparison was run on Python 3.13 with moto 5.2.6, placebo 0.10.0, responses 0.26.3, respx 0.23.1, pook 2.1.6,",
        "vcrpy 9.4.2, pytest-recording 0.15.0, kmock 0.8 and proxy-mock 3.0.0. The VCR cassettes were recorded once",
        "from a stand-in server and replayed with `--block-network`. Raw numbers: [`data/head_to_head.tsv`](data/head_to_head.tsv).",
    ]
    return "\n".join(out) + "\n"


SERVICE_NAMES = {
    "dynamodb": "DynamoDB",
    "events": "EventBridge",
    "kinesis": "Kinesis Data Streams",
    "lambda": "Lambda",
    "s3": "S3",
    "sns": "SNS",
    "sqs": "SQS",
    "textract": "Textract",
}


def _texts(observed: Any) -> list[str]:
    """Every error message in the observations of a snapshot."""
    if not isinstance(observed, dict):
        return []
    return [t for k, v in observed.items() for t in ([str(v)] if k == "message" else _texts(v))]


def wording(r: dict) -> str:
    """Where the error text of a row in limits.json is from. A snapshot can show the code and not hold the text."""
    if "error" not in r:
        return ""
    if r["verified_on_aws"]:
        shape = ".+".join(re.escape(part) for part in re.split(r"\{\w+\}", r["error"]["message"]))
        observed = json.loads((ROOT / r["verified_on_aws"]).read_text())["observed"]
        if any(re.fullmatch(shape, text) for text in _texts(observed)):
            return "as recorded"
    if "message_source" in r:
        return f"[seen here]({r['message_source']})"
    return "general" if r.get("message_verified") is False else "as for the same rule above"


def limits_page() -> str:
    rows = json.loads((ROOT / "src" / "mockkit" / "data" / "limits.json").read_text())

    def answer(r: dict) -> str:
        if r.get("effect") == "cap":
            return "no error, a shorter page"
        text = f"`{r['error']['code']}`, {r['error']['status']}"
        return text + (", for that entry only: the call succeeds" if r.get("effect") == "entry" else "")

    def seen(r: dict) -> str:
        if not r["verified_on_aws"]:
            return "not yet"
        date = json.loads((ROOT / r["verified_on_aws"]).read_text())["header"]["date"]
        return f"[{date}](../{r['verified_on_aws']})"

    out = [
        "<!-- Generated by tools/gen_docs.py from src/mockkit/data/limits.json. Do not edit by hand. -->",
        "# AWS limits",
        "",
        "AWS refuses a request that is over a documented size or count. mockkit does the same, before a stub or moto",
        "answers, so a batch of 26 writes fails in the test and not in production.",
        "",
        "## Switches",
        "",
        "| Where | Value | For |",
        "|---|---|---|",
        '| `"limits"` at the top of a mock file | `true` (default), `"warn"`, `false` | the test that loads the file |',
        "| `Kit(limits=...)`, `AwsMock(limits=...)` | the same, in Python | one Kit or mock |",
        "| ini `mockkit_limits` | `true`, `warn`, `false` (also `1`, `on`, `yes`, `0`, `off`, `no`) | the whole test run |",
        "",
        'In the `[tool.pytest]` table of pytest 9 write the value in quotes: `mockkit_limits = "false"`.',
        "",
        "- `warn` answers the call and gives a Python warning. `false` does nothing.",
        "- A mock file wins over the Kit and the ini file. Of several files, the first that has the key wins: a test's",
        "  own file comes before its module's.",
        "- Mocks inside each other: the innermost one that has a switch decides. A mock without one keeps what is around",
        "  it, so `limits = false` for the run also holds in an `AwsMock([...])` your test opens.",
        "- `--mockkit-record` talks to AWS, so nothing is checked here.",
        "",
        "## What your code sees",
        "",
        "The error is a normal `ClientError` with AWS's code, status and text. Why mockkit answered it is not in",
        "`Error.Message`, because your code may compare that text. It is in",
        '`e.response["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-limit"]`, under the traceback of a failed test, and',
        "after `unused stub ...` when your code caught the error and went on:",
        "",
        "```text",
        "unused stub test_send.json#aws[0]",
        "sqs.SendMessageBatch got AWS.SimpleQueueService.TooManyEntriesInBatchRequest from mockkit: mockkit limit: 10 "
        "entries; this request has 11 (https://docs.aws.amazon.com/...); switch off with ...",
        "```",
        "",
        "## The limits",
        "",
        "**Verified on AWS** is the date of the recording in `conformance/snapshots/aws` that shows AWS answering this",
        'error; "not yet" means the row comes from the documentation page in **Source** only. **Error text** says where',
        "the wording is from: recorded, seen on AWS by someone else (link), or general, so do not compare it.",
        "",
    ]
    for service, name in SERVICE_NAMES.items():
        out += [
            f"### {name}",
            "",
            "| Operation | AWS allows | Else | Error text | Source | Verified on AWS |",
            "|---|---|---|---|---|---|",
        ]
        for r in rows:
            if r["service"] == service:
                says = r["says"].replace("{max}", f"{r['max']:,}")
                source = f"[page]({r['source']}), {r['checked']}"
                out.append(f"| `{r['operation']}` | {says} | {answer(r)} | {wording(r)} | {source} | {seen(r)} |")
        out.append("")
    out += [
        "## What is not checked",
        "",
        "| Limit | Why |",
        "|---|---|",
        '| A DynamoDB value with no type or two (`{}`, `{"S": ..., "N": ...}`) | It is no size or count. AWS refuses it, a '
        "stub answers it |",
        "| Two puts of one item with other attributes, in a batch or a transaction | The request does not name the key. "
        "Seen when another action on the table names it, or with `moto` for transactions |",
        "| The size of an item after `UpdateItem` | Only the key and the values the expression sets are known; `moto` "
        "knows the item |",
        "| S3 parts under 5 MiB (`EntityTooSmall`) | `CompleteMultipartUpload` does not carry sizes; `moto` checks it |",
        "| A topic's own `MaximumMessageSize` | Read from `moto` when it holds the topic. With stubs only, the default "
        'of 256 KiB is used: set `"limits": false` for a topic you raised |',
        "| Message attributes of one entry in a batch (more than 100) | Not documented whether the call or the entry "
        "fails |",
        "| Answers over a limit (6 MB from Lambda, 1 MB from Query) | The limits are about requests |",
        "",
        "Where moto is stricter than AWS, moto's error comes through: an item of exactly 400 KB, a `TransactGetItems`",
        "of more than 25 actions, and Kinesis requests between 5 and 10 MiB.",
    ]
    return "\n".join(out) + "\n"


def outputs() -> dict[Path, str]:
    return {
        DOCS / "limits.md": limits_page(),
        DOCS / "cookbook.md": cookbook(),
        DOCS / "comparison.md": comparison(),
        DOCS / "assets" / "comparison-light.svg": chart("light"),
        DOCS / "assets" / "comparison-dark.svg": chart("dark"),
    }


if __name__ == "__main__":
    for path, text in outputs().items():
        path.write_text(text)
        print(path.relative_to(ROOT), len(text), file=sys.stderr)
