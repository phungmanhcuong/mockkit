# Conformance: is mockkit like AWS?

One case body runs on real AWS once (`python -m conformance.record`) and against mockkit on every change
(`pytest conformance`). The result is [docs/conformance.md](../docs/conformance.md).

| Mode | The body meets | Compared |
|---|---|---|
| `mockkit-moto` | mockkit with moto | every observation |
| `mockkit-stub` | mockkit with stubs, no moto (`stub_mode.py`) | what mockkit decides itself: limits, status, always-sent fields, Region |
| `mockkit-flow` | a `story.on` consumer in front of the queue (`flow_mode.py`) | what the consumer was handed |

| File | Holds |
|---|---|
| `cases/` | the bodies. Changing one makes its snapshot stale: it must be recorded again |
| `resources.py`, `functions/` | set-up and clean-up; the Lambda function the cases deploy |
| `snapshots/aws/` | what AWS answered. Written by the record workflow, never by hand |
| `known-differences.json` | where mockkit differs, per mode, with what it answers instead (`sees`), reason and owner |
| `other-messages.json` | errors with AWS's code and status and other words. They fail nothing; one that is not listed does |
| `not-applicable.json` | what a mode cannot show, and why |
| `waiting-for-aws.json` | cases without a snapshot. They count as nothing; recording removes them |
| `no-request-ids.json` | the first 36 snapshots, pinned by hash. Can only shrink |
| `documented-not-observed.json` | rare events nobody can record on demand: AWS's sentence instead |

A new case needs: the body, a plan in `stub_mode.py` or a reason in `not-applicable.json` for each mode, and a row in
`waiting-for-aws.json` until it is recorded. A test says what is missing. A line in `known-differences.json` is the
owner's to add: it is not a way to make a case pass.

When a difference is gone (a limit is added, moto is corrected), the compare run fails with "no longer differs":
delete the entry and run `python -m conformance.report`.

[AWS-SETUP.md](AWS-SETUP.md): the sandbox account, the permissions, and how to check that a snapshot came from AWS.
