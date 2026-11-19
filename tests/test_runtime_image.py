"""The suite runs on the runtime the image ships: no pip, in the venv or the system Python."""

import importlib.util


def test_the_runtime_carries_no_pip() -> None:
    assert importlib.util.find_spec("pip") is None
