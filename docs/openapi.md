# OpenAPI contracts

When a third-party API publishes an OpenAPI document, use it twice: to write the stubs, and to keep them and your
requests honest.

```mermaid
flowchart LR
    S["spec.yaml"] -->|"mockkit openapi"| M["mocks/api.json<br/>one stub per operation"]
    M -->|edit values| M
    S -. "checked on every load" .-> M
    T["test run"] -->|requests your code sends| C{"contract check"}
    S -. schemas .-> C
    C -->|violation| F["test fails at teardown"]
```

## Generate stubs

```bash
uv run mockkit openapi specs/carrier.yaml -o mocks/carrier.json
```

For each operation: the lowest 2xx response; its `example` or first `examples` value if the spec has one, otherwise
values generated from the schema with a fixed seed (`--seed`). Handles `$ref` (including cycles), `allOf`, `oneOf`,
`anyOf`, `nullable` (3.0) and type lists (3.1), formats (`date-time`, `date`, `uuid`, `email`, `uri`), enums, numeric
and length bounds, and leaves out `writeOnly` fields.

## Check stubs

The generated file has `"openapi": "<path to spec>"`. With that key, each time the file loads every HTTP stub is
checked: the path and method exist, the status is documented (exact, `2XX` range, or `default`), and the JSON body fits
the schema, formats included.

```bash
uv run mockkit check mocks/carrier.json
```

## Check requests

With the same key, every request a stub answers is checked against the operation: required query parameters, their
schemas, and the JSON request body. The stub still answers, so the test reports the contract violation itself, not a
side effect of a fake error status:

```text
request POST /v1/labels breaks the contract: body at weight_g: '750' is not of type 'integer'
```

> [!TIP]
> Run [oasdiff](https://github.com/oasdiff/oasdiff) in CI on the spec itself, comparing with the base branch:
> `oasdiff breaking --fail-on ERR origin/main:api.yaml api.yaml`. Without `--fail-on` it only reports.
