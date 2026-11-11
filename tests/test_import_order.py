"""Every module imports cleanly as the FIRST import of a fresh interpreter (no import cycles)."""

import subprocess
import sys

import pytest

MODULES = [
    "app.lan_api.models",
    "app.lan_api.client",
    "app.device",
    "app.device.state",
    "app.iot_api.client",
    "app.hass.router",
    "app.web.server",
    "app.main",
]


@pytest.mark.parametrize("module", MODULES)
def test_module_imports_first(module: str) -> None:
    result = subprocess.run(  # fixed argv: this interpreter + a literal module name
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
