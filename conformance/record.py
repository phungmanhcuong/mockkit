"""Record the AWS side: `python -m conformance.record [rule ...]` (needs AWS credentials and a sandbox account).

Runs each case against real AWS in us-east-1, creating tagged resources it deletes again, and writes
`snapshots/aws/<rule>.json`. A person reads the diff of the snapshots before they are merged."""

from __future__ import annotations

import sys

from . import cases as _cases  # noqa: F401 - registers the cases
from .framework import CASES, AwsTarget, observe_case, write_snapshot


def main(argv: list[str]) -> int:
    rules = argv or sorted(CASES)
    for rule in rules:
        c = CASES[rule]
        print(f"recording {rule} ...", flush=True)
        path = write_snapshot(c, observe_case(c, AwsTarget()))
        print(f"  wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
