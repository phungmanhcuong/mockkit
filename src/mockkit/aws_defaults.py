"""A test needs no Region and no keys of its own. Only what is missing is filled in: a Region or keys that a project
sets for its tests stay."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Any
from unittest import mock

from botocore.credentials import Credentials
from botocore.session import Session

REGION = "us-east-1"
FAKE = "testing"
KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
TOKEN = "AWS_SESSION_TOKEN"
_REAL = re.compile(r"(AKIA|ASIA)[A-Z0-9]{16}")  # the form of a real key id
_SHELL = {k: os.environ.get(k) for k in (*KEYS, TOKEN)}  # as the tests were started


def with_region() -> Callable[[], None]:
    """While the tests run, a client made where no Region is set anywhere gets us-east-1 instead of a NoRegionError.
    This holds for the whole run, because a client is often made when a file is loaded. Returns how to undo it."""
    original = Session._resolve_region_name

    def resolve(self: Session, region_name: str | None, config: Any) -> Any:
        found = original(self, region_name, config)
        if found is None:
            found = self._last_client_region_used = REGION
        return found

    patch = mock.patch.object(Session, "_resolve_region_name", resolve)
    patch.start()
    return patch.stop


def environment() -> tuple[dict[str, str], list[str]]:
    """What to set and what to remove for one test: fake keys where there are none, and in place of real ones that came
    from the shell. Keys in the environment win over those of a profile, so the ones of `~/.aws` are not used either.
    What a conftest.py or a fixture has set is kept."""
    key = os.environ.get(KEYS[0])
    real = key is not None and key == _SHELL[KEYS[0]] and _REAL.fullmatch(key) is not None
    old_token = real and TOKEN in os.environ and os.environ[TOKEN] == _SHELL[TOKEN]
    return (dict.fromkeys(KEYS, FAKE) if key is None or real else {}), [TOKEN] if old_token else []


def sign(client: Any) -> None:
    """A client that was made before the test, without keys, can sign what it sends to moto."""
    signer = getattr(client, "_request_signer", None)
    if signer is not None and getattr(signer, "_credentials", FAKE) is None:
        signer._credentials = Credentials(FAKE, FAKE, method="mockkit")
