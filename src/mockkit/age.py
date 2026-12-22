"""How old a recording is (design P). A service changes what it answers, and botocore's model says so in its releases,
so a recording far from the installed botocore may no longer be true. The `recorded` header of the file holds both."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

import botocore

# mockkit's own choice: botocore releases on most working days, so 100 releases are about five months. How many
# releases a minor version had is not in a version number: across two minor versions the count is a lower bound, and
# more than one minor version apart is always far.
RELEASES_APART = 100
MINORS_APART = 1


def _version(text: Any) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(text))
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _far(recorded: Any, installed: str) -> str | None:
    one, two = _version(recorded), _version(installed)
    if one is None or two is None:
        return f"its botocore version {recorded!r} is not readable" if one is None else None
    old, new = sorted((one, two))
    if old[0] != new[0]:
        apart = "another major version"
    elif new[1] - old[1] > MINORS_APART:
        apart = f"{new[1] - old[1]} minor versions apart"
    else:
        releases = new[2] - old[2] if new[1] == old[1] else new[2] + 1
        if releases <= RELEASES_APART:
            return None
        apart = f"at least {releases} releases apart"
    return f"recorded with botocore {recorded}, {installed} is installed: {apart}"


def doubts(head: Any, max_days: int | None = None) -> list[str]:
    """Why a recording with this `recorded` header may no longer say what AWS answers; empty when nothing does.
    Days count only against a limit the user gave."""
    head = head if isinstance(head, dict) else {}
    out = []
    far = _far(head.get("botocore"), botocore.__version__)
    if far:
        out.append(far)
    try:
        when = date.fromisoformat(str(head.get("date")))
    except ValueError:
        return [*out, "its age is unknown (no readable date in the `recorded` header)"]
    days = (date.today() - when).days
    if max_days is not None and days > max_days:
        out.append(f"recorded on {when}, {days} days ago; the limit is {max_days}")
    return out
