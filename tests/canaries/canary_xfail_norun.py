"""Run by tests/test_ci_knobs.py, never collected on its own."""

import pytest


@pytest.mark.xfail(run=False, reason="canary: never runs, so with MOCKKIT_NO_SKIPS it must fail the run")
def test_wrong_but_not_run():
    raise AssertionError("xfail(run=False) hides this")
