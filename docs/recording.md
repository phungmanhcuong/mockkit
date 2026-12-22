# Recording real AWS responses

Writing stubs by hand is fine for one item. For large or unfamiliar responses, record them once from a sandbox
account and replay them offline.

```bash
AWS_PROFILE=sandbox uv run pytest tests/test_x.py::test_y --mockkit-record
```

1. The test's mock file (create it with `{}`) gets an `aws` section with every call the test made.
2. Each recorded call replays once, in order, so page 1 cannot answer the request for page 2.
3. The output is stable (sorted keys, 2-space indent), so a re-record shows only real changes in the diff.

> [!WARNING]
> Record only synthetic data from a sandbox account, and read the file before you commit it. Redaction works on
> field names and patterns; it cannot see personal data inside item attributes, Lambda payloads or Textract text.

## What is redacted

| In the recording | Becomes |
|---|---|
| `SecretAccessKey`, `SessionToken`, `SecretString`, `Password`, `PrivateKey`, tokens, … | `"REDACTED"` in responses, `{"$exists": true}` in request matches |
| SSM `SecureString` values | same as above |
| Account ids in ARNs, account fields and SQS queue URLs | `123456789012` (other 12-digit numbers are left alone) |
| Access key ids (`AKIA…`, `ASIA…`) | masked |
| botocore's auto-filled idempotency tokens | left out of `match`, so replay does not depend on a random UUID |

## Safety rails

- `--mockkit-record` is refused when `CI` is set (`MOCKKIT_ALLOW_RECORD=1` overrides).
- A test that fails, errors or is skipped never writes its recording.
- Record mode accepts exactly one mock file per test.

## Old recordings

A recording says when it was made and with which botocore (`recorded` in the file). A service may answer differently
today, so mockkit compares that with what is installed:

| Where | What it says |
|---|---|
| End of the pytest run, "mockkit notes" | Recordings made with a botocore more than 100 releases, or more than one minor version (1.41 and 1.43), from the installed one. A note only: the test passes |
| `--mockkit-strict-age` | Those fail the test instead |
| `--mockkit-strict-age=90` | Also those made more than 90 days ago |
| `mockkit doctor [PATH]` | Every mock file with AWS stubs, oldest first, and which to record again |

A file without the header was written by hand or recorded before 0.11: its age is unknown. `mockkit doctor` and
`--mockkit-strict-age` say so, and it does not fail. A version number does not show how many releases an earlier minor
version had, so across two minor versions mockkit counts the least there can be.

## HTTP recording

mockkit records AWS calls only. For third-party HTTP APIs, use
[pytest-recording](https://github.com/kiwicom/pytest-recording) (VCR.py); in the [comparison](comparison.md) its
cassettes replayed offline with `--block-network`.

## Fidelity of recordings

The `fidelity/` folder runs an example app against real engines, records the calls, replays them offline and compares
results. On real AWS (DynamoDB, Lambda, Textract) and on DynamoDB Local, the Lambda runtime emulator and OpenSearch,
every replay gave the same result as the live call (`fidelity/report_aws.tsv`, `fidelity/report_local.tsv`).

> [!NOTE]
> The local Lambda emulator (RIE) does not set `FunctionError` when a handler raises; real Lambda does. Record Lambda
> stubs from real AWS.
