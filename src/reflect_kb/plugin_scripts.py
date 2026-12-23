"""Load the stdlib-only scripts that ship beside the plugin hooks."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any


def scripts_dir() -> Path:
    bundled = Path(__file__).parent / "_plugin"
    root = bundled if bundled.is_dir() else Path(__file__).resolve().parents[2] / "plugin"
    return root / "scripts"


def plugin_module(name: str) -> Any:
    scripts = str(scripts_dir())
    if scripts not in sys.path:
        sys.path.append(scripts)
    return importlib.import_module(name)
