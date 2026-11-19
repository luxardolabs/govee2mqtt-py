"""The suite runs on the runtime the image ships: no pip, in the venv or the system Python."""

import importlib.util
import subprocess
import sys
from pathlib import Path


def test_the_venv_carries_no_pip() -> None:
    assert importlib.util.find_spec("pip") is None


def test_the_system_python_carries_no_pip() -> None:
    # the venv does not see the system site-packages, so ask the base interpreter itself
    probe = "import importlib.util, sys; sys.exit(importlib.util.find_spec('pip') is not None)"
    base_python = Path(sys.base_prefix) / "bin" / "python3"
    result = subprocess.run([str(base_python), "-I", "-c", probe], check=False)
    assert result.returncode == 0, f"pip is installed in {base_python}"
