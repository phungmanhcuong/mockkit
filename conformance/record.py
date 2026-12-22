"""Record the AWS side: `python -m conformance.record [rule ...]` (needs AWS credentials and a sandbox account).

Runs each case against real AWS in us-east-1, creating tagged resources it deletes again, and writes
`snapshots/aws/<rule>.json` with the request id of every call and, in the workflow, the run. A person reads the diff
of the snapshots before they are merged. The printed hashes stay in the log of the run, where a pull request cannot
change them: they must be those of the files in the pull request."""

from __future__ import annotations

import os
import sys

from . import cases as _cases  # noqa: F401 - registers the cases
from .framework import (
    CASES,
    ROLE,
    AwsTarget,
    file_hash,
    observe_case,
    read_snapshot,
    services_of,
    write_snapshot,
)


def main(argv: list[str]) -> int:
    elsewhere = sorted(k for k in os.environ if k.startswith("AWS_ENDPOINT_URL"))
    if elsewhere:
        print(f"not recording: {elsewhere} send the calls somewhere else than AWS")
        return 1
    rules = argv or sorted(CASES)
    failed = []
    for rule in rules:
        c = CASES[rule]
        if not argv and "lambda" in services_of(c) and not os.environ.get(ROLE):
            print(f"skipped {rule}: {ROLE} is not set (AWS-SETUP.md, step 4)")  # it stays "waiting for AWS"
            continue
        print(f"recording {rule} ...", flush=True)
        before = read_snapshot(rule)
        target = AwsTarget()
        try:
            observed = observe_case(c, target)
            path = write_snapshot(c, observed, target.requests)
        except Exception as e:  # the case cleans up after itself; the others still run
            failed.append(rule)
            print(f"  FAILED: {type(e).__name__}: {e}")
            continue
        change = "new" if before is None else "same" if before["observed"] == observed else "CHANGED"
        print(f"  wrote {path.name} sha256={file_hash(path)} observations: {change}")
    if failed:
        print(f"failed: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
