# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-03

Learned from a head-to-head with moto, botocore Stubber, placebo, responses, respx, pook, pytest-httpserver, kmock,
proxy_mock and pytest-recording ([comparison](docs/comparison.md)). Each behaviour change has a test that fails on 0.1.0.

### Added
- Stubbed AWS errors go through botocore's own retry decision; results match real botocore over HTTP for 7 retry
  configurations × 2 error patterns. The backoff sleep is skipped.
- Async clients (aiobotocore, aioboto3) are answered from the same stubs.
- Requests answered by stubs under an `openapi` contract are checked against it (query parameters, JSON body).
- HTTP `fault`: `connection_reset` and `empty_response`.
- HTTP `match.json_exact` for exact request bodies.
- HTTP `template: true`: responses filled from `{{path.x}}`, `{{query.x}}`, `{{json.a.b}}`.
- Documentation site in `docs/`, generated cookbook and comparison pages, logo and charts.

### Changed
- The `mockkit` marker alone activates the mocks. Before, a test without the fixture argument made real calls.
- The HTTP server stops in about 20 ms instead of 0.5 s (the test suite went from 36 s to about 10 s).

## [0.1.0] - 2026-12-02

### Added
- JSON stubs for any boto3 service, checked against botocore models on load; partial matching, `times`, plain
  DynamoDB JSON, Lambda payloads, Textract responses built from documents.
- HTTP stubs served by a local server; OpenAPI stub generation and contract checks.
- Recording from real AWS with redaction; OpenAI fake data cached in files (experimental).
- pytest plugin with strict teardown checks; CLI `mockkit check | openapi | fake`.

[0.2.0]: https://github.com/phungmanhcuong/mockkit/compare/9fc66e4...main
[0.1.0]: https://github.com/phungmanhcuong/mockkit/tree/9fc66e4
