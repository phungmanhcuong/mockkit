"""pytest plugin: `@pytest.mark.mockkit("mocks/x.json")` + the `mockkit` fixture. `--mockkit-record` records AWS."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from . import Kit


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.getgroup("mockkit").addoption("--mockkit-record", action="store_true",
                                         help="send AWS calls to real AWS and write them into the test's mock file")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "mockkit(*files, strict=True): mock files (paths relative to the test file)")


@pytest.fixture
def mockkit(request: pytest.FixtureRequest) -> Iterator[Kit]:
    files: list[str] = []
    strict = True
    for m in reversed(list(request.node.iter_markers("mockkit"))):   # module/class markers first
        files += m.args
        strict = m.kwargs.get("strict", strict)
    kit = Kit(*files, base=Path(request.node.path).parent, record=request.config.getoption("mockkit_record"),
              strict=strict)
    with kit:
        yield kit
