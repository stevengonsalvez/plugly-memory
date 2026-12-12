"""Resolve product environment aliases without mutating process state.

Explicit PLUGLY_MEMORY_* values win, including empty strings. Legacy
REFLECT_* settings remain readable, and storage paths retain existing defaults.
Keep this stdlib-only file identical to the standalone plugin copy.
"""
from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TypeVar

LEGACY_PREFIX = "REFLECT_"
CANONICAL_PREFIX = "PLUGLY_MEMORY_"
CLI_NAMES = ("plugly-memory", "reflect")  # canonical first, then legacy
PLUGIN_NAMES = CLI_NAMES                    # the plugin carries the same two identities
_Default = TypeVar("_Default")


def canonical_name(name: str) -> str:
    """Return canonical alias, leaving unrelated environment names unchanged."""
    if name.startswith(LEGACY_PREFIX):
        return CANONICAL_PREFIX + name[len(LEGACY_PREFIX):]
    return name


def getenv(name: str, default: _Default = None, *, environ: Mapping[str, str] | None = None) -> str | _Default:
    """Read current environment on every call; canonical presence wins."""
    source = os.environ if environ is None else environ
    canonical = canonical_name(name)
    if canonical in source:
        return source[canonical]
    return source.get(name, default)


def find_cli() -> str | None:
    """Locate the engine executable: PATH first, then the off-PATH uv tool dir.

    Hooks run with a minimal PATH, so an install in ~/.local/bin (canonical or
    legacy name) is invisible to shutil.which alone.
    """
    for name in CLI_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for name in CLI_NAMES:
        candidate = Path.home() / ".local" / "bin" / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def plugin_roots(environ: Mapping[str, str] | None = None) -> list[str]:
    """Install directories of the active plugly-memory or legacy reflect plugin.

    Read from Claude's plugin registry, so any marketplace and either identity
    counts but a different plugin that happens to ship the same file never does.
    Without a usable registry entry, fall back to cache directories named after
    one of the two identities (``cache/<marketplace>/<plugin>/<version>``).
    """
    source = os.environ if environ is None else environ
    config = Path(source.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    roots: list[str] = []
    try:
        plugins = json.loads((config / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))["plugins"]
        for plugin_id, entries in plugins.items():
            if plugin_id.split("@")[0] in PLUGIN_NAMES:
                roots.extend(str(e["installPath"]) for e in entries if isinstance(e, dict) and e.get("installPath"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        roots = []
    if roots:
        return roots
    cache = config / "plugins" / "cache"
    return [str(path) for name in PLUGIN_NAMES for path in sorted(cache.glob(f"*/{name}/*")) if path.is_dir()]


def subprocess_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy environment and expose both spellings to older child processes."""
    source = os.environ if environ is None else environ
    resolved = dict(source)
    for name, value in source.items():
        if name.startswith(LEGACY_PREFIX):
            resolved.setdefault(canonical_name(name), value)
    for name, value in tuple(resolved.items()):
        if name.startswith(CANONICAL_PREFIX):
            resolved[LEGACY_PREFIX + name[len(CANONICAL_PREFIX):]] = value
    return resolved


if __name__ == "__main__":
    import argparse
    import re
    import shlex

    parser = argparse.ArgumentParser(description="Export compatible product environment names")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--shell", action="store_true")
    group.add_argument("--plugin-roots", action="store_true", help="print active plugin install directories")
    args = parser.parse_args()
    if args.plugin_roots:
        print("\n".join(plugin_roots()))
        raise SystemExit(0)
    for key, value in sorted(subprocess_env().items()):
        if key.startswith((LEGACY_PREFIX, CANONICAL_PREFIX)) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            print(f"export {key}={shlex.quote(value)}")
