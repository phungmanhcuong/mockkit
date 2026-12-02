# Contributing

Thanks for helping. Bug reports with a failing test are the most useful thing you can send.

## Set up

```bash
git clone https://github.com/phungmanhcuong/mockkit && cd mockkit
uv sync --all-extras
```

## Check your change

```bash
uv run ruff check . && uv run ruff format --check .   # lint and format
uv run mypy src                                       # types (strict)
uv run pytest                                         # library tests + examples + docs checks
```

CI runs the same on Python 3.10, 3.13 and 3.14.

## Rules for changes

- **Test first.** A fix or feature comes with a test that fails without it. Say in the pull request what the test
  showed before the change.
- **Keep the library small.** Prefer reusing botocore, pytest-httpserver and jsonschema over new code.
- **No network in tests.** Use fake credentials; point any client that might escape at a closed local port.

## Docs

`docs/cookbook.md`, `docs/comparison.md` and the chart SVGs are generated. After changing `examples/howto` or
`docs/data/head_to_head.tsv`, run:

```bash
uv run python tools/gen_docs.py
```

`tests/test_docs.py` fails when a generated file is out of date, a link is broken, or a code block in the README no
longer matches the file it shows.
