"""`python -m conformance.leftovers`: list resources still tagged `mockkit-conformance=1` in the sandbox Region and
exit 1 if there are any. The record workflow runs it after the cases; it needs AWS credentials."""

from __future__ import annotations

import sys

from .framework import REGION, TAG


def main() -> int:
    import boto3

    ((key, value),) = TAG.items()
    tagging = boto3.client("resourcegroupstaggingapi", region_name=REGION)
    found: list[str] = []
    for page in tagging.get_paginator("get_resources").paginate(TagFilters=[{"Key": key, "Values": [value]}]):
        found += [r["ResourceARN"] for r in page["ResourceTagMappingList"]]
    if found:
        print("left behind:\n  " + "\n  ".join(found))
        return 1
    print("nothing left with the tag")
    return 0


if __name__ == "__main__":
    sys.exit(main())
