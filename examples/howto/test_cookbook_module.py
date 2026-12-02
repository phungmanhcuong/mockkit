"""A default stub file for a whole module, and a test that overrides it with its own file."""

import inventory
import pytest

# every test in this module gets this file; strict=False because some tests answer GetItem from their own file
pytestmark = [pytest.mark.usefixtures("env"), pytest.mark.mockkit("mocks/27_module_default.json", strict=False)]


def test_uses_the_module_default():
    assert inventory.get_stock("anything") == 1


@pytest.mark.mockkit("mocks/01_stock_found.json")  # the closest marker's file is tried first
def test_own_file_wins():
    assert inventory.get_stock("kettle") == 12
