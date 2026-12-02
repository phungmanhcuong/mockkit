# How it works

## AWS calls

mockkit answers at botocore's `before-call` event, the same hook botocore's own `Stubber` uses, but for every client,
including clients created before the test started and async clients.

```mermaid
sequenceDiagram
    autonumber
    participant Code as your code
    participant Boto as botocore client
    participant Kit as mockkit
    Code->>Boto: table.get_item(Key=...)
    Boto->>Boto: before-parameter-build (DynamoDB resource layer types the request)
    Boto->>Kit: before-parameter-build (mockkit keeps a copy of the request)
    Boto->>Boto: validate request against the service model
    Boto->>Kit: before-call
    Kit->>Kit: first stub whose match fits (innermost active mock first)
    alt stub is an error
        loop while botocore's needs-retry says retry
            Kit->>Boto: needs-retry (same handlers as a real call)
            Kit->>Kit: next matching stub (no sleep)
        end
    end
    Kit-->>Boto: (HTTP status, parsed response)
    Boto->>Boto: after-call (resource layer turns typed values into Python)
    Boto-->>Code: response, or the modeled exception
```

What botocore still does, so a stub behaves like a real response:

| Step | Effect in tests |
|---|---|
| Request validation | A missing or wrong parameter raises `ParamValidationError`, as against AWS |
| Resource layer | `boto3.resource("dynamodb")` returns plain Python values from typed stubs |
| Modeled exceptions | `client.exceptions.ConditionalCheckFailedException` is raised for that error code |
| Retry decision | Throttles and 5xx are retried by the same rules as a real call |

What mockkit adds on top: the load-time check of every stub against the output shape, the error code list and the
request parameter names; the partial matcher; the call log; and the teardown checks.

## HTTP calls

HTTP stubs are served by a real server on `127.0.0.1` (pytest-httpserver, polling every 20 ms so a test pays ~20 ms
to stop it). Any client library works because nothing is patched in-process.

```mermaid
flowchart LR
    C["your code<br/>requests · httpx · urllib3 · opensearch-py"] -->|"HTTP to mockkit.url"| S["local server"]
    S --> D{"first stub where method, path,<br/>query, headers, body match"}
    D -->|found| F{"fault?"}
    F -->|connection_reset / empty_response| X["connection error at the client"]
    F -->|no| R["status + body<br/>(templated if template: true)"]
    D -->|none| U["501 + recorded as unmatched"]
    R --> K["contract check of the request<br/>(if the file has openapi)"]
```

## Teardown

```mermaid
flowchart TD
    E["test ends"] --> P{"test passed?"}
    P -->|no| N["report the test's own failure only;<br/>never write a recording"]
    P -->|yes| A{"unused stubs?<br/>unmatched HTTP calls?<br/>contract violations?"}
    A -->|any| FAIL["test fails with the list"]
    A -->|none| OK["pass"]
```

## Nesting and threads

Mocks nest: an `AwsMock` opened inside a test that already has file stubs answers first, and anything it has no stub
for falls through to the outer one. The dispatcher takes a snapshot of the active mocks under a lock, so calls from
threads are safe. Handlers stay attached to a client after the test and do nothing when no mock is active.
