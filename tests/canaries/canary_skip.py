"""Run by tests/test_ci_knobs.py, never collected on its own (the name does not start with test_)."""

import pytest


def test_skipped():
    pytest.skip("canary: a skipped test must count as a failure when MOCKKIT_NO_SKIPS is set")
