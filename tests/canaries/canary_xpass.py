"""Run by tests/test_ci_knobs.py, never collected on its own."""

import pytest


@pytest.mark.xfail(reason="canary: passes, so with xfail_strict it must fail the run")
def test_unexpected_pass():
    assert True
