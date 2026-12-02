"""pytest plugin: `@pytest.mark.mockkit("mocks/x.json")` + the `mockkit` fixture. `--mockkit-record` records AWS."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest

from . import Kit
from .spec import env_flag


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.getgroup("mockkit").addoption(
        "--mockkit-record",
        action="store_true",
        help="send AWS calls to real AWS and write them into the test's mock file",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "mockkit(*files, strict=True): mock files (paths relative to the test file)")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Any, None]:
    outcome: Any = yield
    rep = outcome.get_result()
    if rep.when in ("setup", "call") and not rep.passed:  # failed, skipped or xfailed: not a clean run
        item.stash[_FAILED] = True


_FAILED = pytest.StashKey[bool]()


@pytest.fixture(autouse=True)
def _mockkit_marker_activates(request: pytest.FixtureRequest) -> None:
    """A `mockkit` marker turns the mocks on even when the test does not take the `mockkit` fixture.
    Without this, a forgotten fixture argument silently sends the calls to the real service."""
    if request.node.get_closest_marker("mockkit") is not None and "mockkit" not in request.fixturenames:
        request.getfixturevalue("mockkit")


@pytest.fixture
def mockkit(request: pytest.FixtureRequest) -> Iterator[Kit]:
    """Files from the closest marker first (function, class, module), so a test's own stubs win."""
    files: list[str] = []
    strict = None
    for m in request.node.iter_markers("mockkit"):
        files += m.args
        if strict is None and "strict" in m.kwargs:
            strict = bool(m.kwargs["strict"])
    record = request.config.getoption("mockkit_record")
    if record and env_flag("CI") and not env_flag("MOCKKIT_ALLOW_RECORD"):
        pytest.fail("--mockkit-record calls real AWS; it is refused when CI is set (MOCKKIT_ALLOW_RECORD=1 overrides)")
    kit = Kit(*files, base=Path(request.node.path).parent, record=record, strict=strict is not False)
    kit.__enter__()
    try:
        yield kit
    finally:
        # a failed test: report that failure, not "unused stub" noise, and never write a recording
        failed = request.node.stash.get(_FAILED, False)
        kit.__exit__(AssertionError if failed else None, None, None)
