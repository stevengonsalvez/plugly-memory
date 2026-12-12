"""Resolve product environment aliases without mutating process state.

Explicit PLUGLY_MEMORY_* values win, including empty strings. Legacy
REFLECT_* settings remain readable, and storage paths retain existing defaults.
Keep this stdlib-only file identical to the standalone plugin copy.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TypeVar

LEGACY_PREFIX = "REFLECT_"
CANONICAL_PREFIX = "PLUGLY_MEMORY_"
CLI_NAMES = ("plugly-memory", "reflect")  # canonical first, then legacy
INSTALL_SOURCE = "git+https://github.com/stevengonsalvez/plugly-memory.git"  # not on PyPI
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
    # Not found: if an in-place upgrade left reflect-kb and plugly-memory fighting over
    # the same files, say how to repair it instead of failing silently.
    hint = launcher_failure_hint()
    if hint:
        print(f"plugly-memory: {hint}", file=sys.stderr)
    return None


def _enabled(plugin_id: str, config: Path, projects: list[Path]) -> bool:
    """Effective enablement: user settings, then project, then local; the last explicit bool wins.

    ``projects`` holds every project directory that applies (the install's own
    project and the current workspace), so a project or local ``false`` overrides
    a user ``true``.
    """
    files = [config / "settings.json"]
    files += [project / ".claude" / "settings.json" for project in projects]
    files += [project / ".claude" / "settings.local.json" for project in projects]
    state = None
    for settings in files:
        try:
            value = json.loads(settings.read_text(encoding="utf-8")).get("enabledPlugins", {}).get(plugin_id)
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(value, bool):
            state = value
    return state is True


def plugin_roots(environ: Mapping[str, str] | None = None, cwd: str | os.PathLike | None = None) -> list[str]:
    """Install directories of an enabled, in-scope plugly-memory or legacy reflect plugin.

    Resolved from Claude's plugin registry, so any marketplace and either identity
    counts, but a disabled install, an install scoped to another project, or a
    different plugin that ships the same file never does. Only when NO registry
    file exists at all (nothing can be verified) do cache directories named after
    one of the two identities (``cache/<marketplace>/<plugin>/<version>``) count.
    A registry that exists but cannot be read yields nothing.
    """
    source = os.environ if environ is None else environ
    config = Path(source.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    # One workspace root decides both which settings apply and which project-scoped installs count.
    workspace = Path(source.get("CLAUDE_PROJECT_DIR") or (cwd if cwd is not None else os.getcwd())).resolve()
    registry = config / "plugins" / "installed_plugins.json"
    if not registry.exists():
        cache = config / "plugins" / "cache"
        return [str(path) for name in PLUGIN_NAMES for path in sorted(cache.glob(f"*/{name}/*")) if path.is_dir()]
    roots: list[str] = []
    try:
        plugins = json.loads(registry.read_text(encoding="utf-8"))["plugins"]
        for plugin_id, entries in plugins.items():
            if plugin_id.split("@")[0] not in PLUGIN_NAMES:
                continue
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("installPath"):
                    continue
                projects = [workspace]
                if entry.get("scope") in ("project", "local"):
                    project = Path(entry.get("projectPath") or "/nonexistent").resolve()
                    if project != workspace and project not in workspace.parents:
                        continue                      # installed for another project
                    if project != workspace:
                        projects.insert(0, project)
                if _enabled(plugin_id, config, projects):
                    roots.append(str(entry["installPath"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    return roots


def distribution_conflict(path: list[str] | None = None, package_importable: bool | None = None) -> str | None:
    """A repair command when the old reflect-kb wheel and plugly-memory both claim reflect_kb.

    pip can install plugly-memory and then remove the old reflect-kb 0.3 by its own
    file list, deleting files the engine just wrote. The bridge (which ships no
    files) is not a conflict. Returns None when the install is healthy.
    """
    import importlib.util
    from importlib import metadata

    repair = (f"in the affected environment run pip uninstall reflect-kb, then "
              f"pip install --force-reinstall '{INSTALL_SOURCE}' "
              f"(uv tool users: uv tool uninstall reflect-kb, then uv tool install --force '{INSTALL_SOURCE}')")
    engine = reflect = None
    # path=None would search nothing; omit it to scan the interpreter's own sys.path.
    for dist in metadata.distributions(**({} if path is None else {"path": path})):
        name = (dist.metadata["Name"] or "").lower().replace("_", "-")
        if name == "plugly-memory":
            engine = dist
        elif name == "reflect-kb":
            reflect = dist
    if engine is None:
        return None
    if package_importable is None:
        package_importable = path is not None or importlib.util.find_spec("reflect_kb") is not None
    if not package_importable:
        return f"plugly-memory is installed but 'import reflect_kb' fails: {repair}"
    if reflect is not None and any(str(f).replace("\\", "/").startswith("reflect_kb/") for f in (reflect.files or [])):
        return f"reflect-kb and plugly-memory both claim reflect_kb: {repair}"
    return None


_PYTHON_NAME = re.compile(r"python[0-9.]*(?:\.exe)?", re.IGNORECASE)
_EXEC_LINE = re.compile(r"^'''exec'\s+(.*)$")


def _launcher_command(cli: str) -> list[str] | None:
    """The interpreter command (path plus its own flags) a console-script launcher runs under.

    Reads a python shebang, `env [-S] python3 [flags]`, or the `'''exec' "<python>" "$0"`
    line pip and uv put under `#!/bin/sh`. None for anything else (a native binary, a plain
    shell script): the caller then inspects the current environment.
    """
    try:
        with open(cli, "rb") as handle:
            lines = [handle.readline(512).decode("utf-8", "replace").strip() for _ in range(6)]
    except OSError:
        return None
    if not lines[0].startswith("#!"):
        return None
    parts = lines[0][2:].split()
    if parts and Path(parts[0]).name == "env":
        rest = [p for p in parts[1:] if p != "-S" and "=" not in p]       # env's own -S and NAME=value
        found = shutil.which(rest[0]) if rest and not rest[0].startswith("-") else None
        parts = [found, *rest[1:]] if found else []
    elif parts and not _PYTHON_NAME.fullmatch(Path(parts[0]).name):
        parts = []
        for line in lines[1:]:
            match = _EXEC_LINE.match(line)
            if match:
                try:
                    tokens = shlex.split(match.group(1))
                except ValueError:
                    break
                parts = tokens[:tokens.index("$0")] if "$0" in tokens else []
                break
    if not parts or not _PYTHON_NAME.fullmatch(Path(parts[0]).name) or not Path(parts[0]).is_file():
        return None
    return parts


def launcher_failure_hint(cli: str | None = None) -> str | None:
    """Repair hint to print when the selected launcher exits non-zero, else None.

    The package lives in the launcher's own environment (a uv tool venv, say), not
    in the interpreter running this code, so inspect that environment when the
    launcher's interpreter can be found; otherwise inspect this one. The interpreter
    runs by its launcher path, unresolved, so two venvs sharing a base binary stay distinct.
    """
    try:
        command = _launcher_command(cli) if cli else None
        if command and os.path.abspath(command[0]) != os.path.abspath(sys.executable):
            import subprocess

            done = subprocess.run([*command, "-I", str(Path(__file__).resolve()), "--distribution-conflict"],
                                  capture_output=True, text=True, timeout=20, check=False)
            return done.stdout.strip() or None
        return distribution_conflict()
    except Exception:  # noqa: BLE001  never let a diagnostic break a hook
        return None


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

    parser = argparse.ArgumentParser(description="Export compatible product environment names")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--shell", action="store_true")
    group.add_argument("--plugin-roots", action="store_true", help="print active plugin install directories")
    group.add_argument("--distribution-conflict", action="store_true", help="print the repair hint, if any")
    parser.add_argument("--launcher", help="with --distribution-conflict: inspect this launcher's environment")
    args = parser.parse_args()
    if args.plugin_roots:
        print("\n".join(plugin_roots()))
        raise SystemExit(0)
    if args.distribution_conflict:
        print((launcher_failure_hint(args.launcher) if args.launcher else distribution_conflict()) or "")
        raise SystemExit(0)
    for key, value in sorted(subprocess_env().items()):
        if key.startswith((LEGACY_PREFIX, CANONICAL_PREFIX)) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            print(f"export {key}={shlex.quote(value)}")
