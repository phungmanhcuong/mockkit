# Fake data from OpenAI

> [!WARNING]
> Experimental. The code path is tested against a fake OpenAI server, but it has not yet been run against the real
> OpenAI API.

Use it when test data must read like real data and agree across fields (an address with a matching country and
currency, product names with plausible prices). For ids, dates and numbers, the [OpenAPI generator](openapi.md) or
Faker is enough.

```bash
export OPENAI_API_KEY=...        # read from the environment only, never written anywhere
uv run mockkit fake specs/shop.yaml --pointer '#/components/schemas/Product' \
    --count 5 --cache tests/fake/products.json --hint "kitchen shop"
```

```mermaid
flowchart LR
    S["JSON Schema"] --> X["strict schema<br/>(closed objects, optional = nullable)"]
    X --> O["OpenAI Responses API<br/>Structured Outputs"]
    O --> V{"valid against the<br/>original schema?<br/>(formats too)"}
    V -->|no| E["error, nothing cached"]
    V -->|yes| C["tests/fake/products.json<br/>(commit it)"]
    C --> T["tests read the file;<br/>no model call"]
```

| Setting | Default |
|---|---|
| Model | `gpt-6-luna` (`MOCKKIT_OPENAI_MODEL`) |
| Reasoning effort | `none` for the default model (`MOCKKIT_OPENAI_REASONING`) |
| Output limit | 16,000 tokens (`MOCKKIT_MAX_OUTPUT_TOKENS`) |
| Stored by OpenAI | no (`store: false`) |
| In CI (`CI` set) | a cache miss fails instead of calling the model; `MOCKKIT_ALLOW_LLM=1` overrides |

The cache key is the schema, the count and the hint; changing the model does not empty the cache. Responses that are
incomplete, refused, the wrong length or off-schema are rejected and never cached.

In Python:

```python
from mockkit.llm import fake

records = fake(schema, count=5, cache="tests/fake/products.json", hint="kitchen shop")
```
