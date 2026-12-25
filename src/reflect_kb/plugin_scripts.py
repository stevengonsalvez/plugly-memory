"""Load the stdlib-only scripts that ship beside the plugin hooks."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any


def scripts_dir() -> Path:
    bundled = Path(__file__).parent / "_plugin"
    root = bundled if bundled.is_dir() else Path(__file__).resolve().parents[2] / "plugin"
    return root / "scripts"


def plugin_module(name: str) -> Any:
    """Import scripts/<name>.py by file path, so a same-named file in the working folder cannot shadow it."""
    scripts = scripts_dir()
    path = scripts / f"{name}.py"
    if not path.is_file():
        raise ImportError(f"plugin script missing: {path}")
    cached = sys.modules.get(name)
    if cached is not None and Path(getattr(cached, "__file__", None) or "").resolve() == path.resolve():
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    # The script's own imports (identity_env, ...) are siblings: look in its folder first while it loads.
    sys.path.insert(0, str(scripts))
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    finally:
        sys.path.remove(str(scripts))
        if str(scripts) not in sys.path:
            sys.path.append(str(scripts))  # later lazy imports inside the script still find siblings
    return module
