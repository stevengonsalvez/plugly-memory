#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Layered TOML Configuration for Reflect.

Load order (later wins):
  1. Plugin default  — reflect.toml next to this package
  2. User override   — ~/.reflect/reflect.toml, then $REFLECT_STATE_DIR/reflect.toml,
                       then $REFLECT_CONFIG
  3. Project override — ./.reflect.toml
  4. Environment variables (REFLECT_DB_PATH, REFLECT_PROVIDERS, etc.)

All layers are deep-merged so a project override can tweak a single key
without restating the entire config.
"""

import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

from identity_env import getenv

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_CONFIG_CACHE: dict[str, Any] | None = None


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge *override* into a copy of *base*."""
    merged = base.copy()
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_toml(path: Path) -> dict[str, Any]:
    """Load a TOML file. Returns empty dict when the file is missing or invalid."""
    if not path.is_file():
        return {}
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except Exception:
        return {}


class ConfigError(Exception):
    """A reflect.toml layer exists but cannot be used.

    str() names the file. label and reason never do: a folder name can be a project name, so a
    report that must stay counts-only prints those instead.
    """

    def __init__(self, message: str, *, label: str = "config", reason: str = "cannot be used") -> None:
        super().__init__(message)
        self.label = label
        self.reason = reason


_TOML_AT = re.compile(r"\(at line \d+(?:, column \d+)?\)")


def _load_toml_strict(path: Path, *, required: bool = False, label: str = "config") -> dict[str, Any]:
    """Parse a layer; a file that exists but cannot be read, decoded or parsed is an error."""

    def fail(reason: str, detail: object = None) -> ConfigError:
        return ConfigError(f"{path}: {detail or reason}", label=label, reason=reason)

    try:
        os.lstat(path)
    except FileNotFoundError:
        if required:
            raise fail("not found") from None
        return {}
    except OSError as exc:  # e.g. an unreadable parent folder: the layer exists but cannot be seen
        raise fail("cannot be read", exc) from exc
    if not path.is_file():  # a directory, or a dangling or looping link
        raise fail("not a regular file")
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except UnicodeDecodeError as exc:
        raise fail("is not valid UTF-8", exc) from exc
    except OSError as exc:
        raise fail("cannot be read", exc) from exc
    except ValueError as exc:  # TOML syntax; only the position is kept for a counts-only report
        where = _TOML_AT.search(str(exc))
        raise fail(f"is not valid TOML {where.group(0)}" if where else "is not valid TOML", exc) from exc


def layer_files() -> list[tuple[str, Path, bool]]:
    """(level, path, required) for every file layer, lowest priority first.

    Levels: "default" (the plugin file), "user" (the files named by
    $REFLECT_CONFIG, $REFLECT_STATE_DIR and ~/.reflect), "project" (./.reflect.toml,
    which is whatever folder the process happens to run in). $REFLECT_CONFIG is
    required to exist: it was named on purpose.
    """
    explicit = getenv("REFLECT_CONFIG")
    explicit_path = Path(explicit).expanduser() if explicit else None
    layers: list[tuple[str, Path, bool]] = [("default", _plugin_default_path(), False)]
    layers += [("user", p, p == explicit_path) for p in reversed(user_layer_paths())]
    project = _project_override_path()
    if project is not None:
        layers.append(("project", project, False))
    return layers


def layer_values(*keys: str) -> list[tuple[str, Any]]:
    """(level, value) of a key path in each file layer, lowest priority first.

    Layers without the key are skipped. Unlike load_config, a layer that cannot
    be parsed, or whose path runs into a non-table, raises ConfigError: callers
    that must not guess (the outbound privacy gate) refuse instead of falling
    back to defaults.
    """
    found: list[tuple[str, Any]] = []
    for level, path, required in layer_files():
        label = "REFLECT_CONFIG" if required else f"{level} layer"
        node: Any = _load_toml_strict(path, required=required, label=label)
        for depth, key in enumerate(keys):
            if not isinstance(node, dict):
                raise ConfigError(f"{path}: {'.'.join(keys[:depth])} is not a table", label=label,
                                  reason=f"{'.'.join(keys[:depth])} is not a table")
            if key not in node:
                break
            node = node[key]
        else:
            found.append((level, node))
    return found


def _plugin_default_path() -> Path:
    """Path to the plugin-bundled reflect.toml."""
    return Path(__file__).resolve().parent.parent / "reflect.toml"


def _user_override_path() -> Path:
    return Path.home() / ".reflect" / "reflect.toml"


def user_layer_paths() -> list[Path]:
    """User-level reflect.toml paths, highest priority first.

    $REFLECT_CONFIG, then $REFLECT_STATE_DIR/reflect.toml, then
    ~/.reflect/reflect.toml. The one place these are resolved: the plugin
    cascade (load_config) and the engine loader (reflect_kb.reflect_config) both read it.
    """
    paths: list[Path] = []
    explicit = getenv("REFLECT_CONFIG")
    if explicit:
        paths.append(Path(explicit).expanduser())
    state = getenv("REFLECT_STATE_DIR")
    if state:
        paths.append(Path(state).expanduser() / "reflect.toml")
    paths.append(_user_override_path())
    return list(dict.fromkeys(paths))


def _project_override_path() -> Path | None:
    """./.reflect.toml, or None when the working folder no longer exists (there is no such file then)."""
    try:
        return Path.cwd() / ".reflect.toml"
    except OSError:
        return None


def sync_enabled() -> bool:
    """Is commit-on-write to the sync outbox switched on? Off unless a user-level layer or
    REFLECT_SYNC_ENABLED turns it on. A ./.reflect.toml cannot (it belongs to whatever folder the
    process runs in), and a config that cannot be read counts as off: nothing may start on a guess."""
    try:
        env = getenv("REFLECT_SYNC_ENABLED")
        if env:
            return env.strip().lower() in ("1", "true", "yes", "on")
        on = False
        for level, value in layer_values("sync", "enabled"):
            if level != "project":
                on = value is True
        return on
    except Exception:  # noqa: BLE001
        return False


PROJECT_SYNC_REFUSAL = "project-level sync settings are not used; put them in the user config"


def project_sync_settings() -> bool:
    """Does ./.reflect.toml set any sync.* key? Then sync commands refuse: a setting that depends on
    the folder a write ran from would let the same note be shared or held by chance. A project file
    that cannot be read counts as yes (fail closed); no working folder means no such file."""
    project = _project_override_path()
    if project is None:
        return False
    try:
        table = _load_toml_strict(project, required=False, label="project layer")
    except Exception:  # noqa: BLE001
        return True
    return isinstance(table, dict) and "sync" in table and (not isinstance(table["sync"], dict) or bool(table["sync"]))


ENV_SYNC_REFUSAL = ("REFLECT_SYNC_EXCLUDE_PROJECTS is per process and is not used for commits; "
                    "put sync exclusions in the user config")


def sync_refusal() -> tuple[str, str] | None:
    """(kind, message) when a commit path must refuse, else None. The policy of a commit must be the
    same for every writer, so nothing that depends on the writer's folder (./.reflect.toml) or on its
    process (REFLECT_SYNC_EXCLUDE_PROJECTS) may shape it: the presence of either is a refusal."""
    if project_sync_settings():
        return "project", PROJECT_SYNC_REFUSAL
    if (getenv("REFLECT_SYNC_EXCLUDE_PROJECTS") or "").strip():
        return "env", ENV_SYNC_REFUSAL
    return None


def split_exclude_names(raw: str) -> list[str]:
    """REFLECT_SYNC_EXCLUDE_PROJECTS: names separated by commas, semicolons or line breaks.

    The one rule: the plugin cascade and the outbound gate (reflect_kb.outbound) both call it.
    """
    return [s.strip() for s in re.split(r"[,;\r\n]", raw) if s.strip()]


def _apply_env_overrides(cfg: dict[str, Any]) -> dict[str, Any]:
    """Apply REFLECT_* environment variables on top of *cfg*."""
    env_map: dict[str, tuple[list[str], type]] = {
        # M4: pluggable mode — highest-priority override for the active mode
        # id (mode_loader.py also consults this before the TOML cascade).
        "REFLECT_MODE": (["mode"], str),
        "REFLECT_DB_PATH": (["storage", "db_path"], str),
        "REFLECT_ARTIFACTS_DIR": (["storage", "artifacts_dir"], str),
        "REFLECT_PROVIDERS": (["discovery", "enabled_providers"], list),
        "REFLECT_STALENESS_DAYS": (["discovery", "staleness_days"], int),
        "REFLECT_LOG_LEVEL": (["telemetry", "log_level"], str),
        "REFLECT_SYNC_EXCLUDE_PROJECTS": (["sync", "exclude_projects"], list),
        "REFLECT_RETENTION_DAYS": (["policies", "retention_days"], int),
        "REFLECT_AUTO_APPROVE": (["policies", "auto_approve_threshold"], float),
        # R2: cross-encoder rerank knobs (recall.py reads the matching
        # RECALL_CROSS_ENCODER / RECALL_CE_TIMEOUT env vars directly since
        # it runs as a standalone uv script; these config keys are the
        # declarative surface for hooks/tools that wire its environment).
        "REFLECT_RECALL_CE_ENABLED": (["recall", "cross_encoder", "enabled"], bool),
        "REFLECT_RECALL_CE_MODEL": (["recall", "cross_encoder", "model"], str),
        "REFLECT_RECALL_CE_CANDIDATES": (["recall", "cross_encoder", "candidates"], int),
        "REFLECT_RECALL_CE_TIMEOUT": (["recall", "cross_encoder", "timeout_s"], int),
        # R16: project-affinity boost strength (recall.py reads the matching
        # RECALL_PROJECT_ALPHA env var directly; this key is the declarative
        # surface for hooks/tools that wire its environment). 0 disables.
        "REFLECT_RECALL_PROJECT_ALPHA": (
            ["recall", "boost", "project_affinity_alpha"], float,
        ),
        # R12: per-arm OOD floors. The retrieval arms are not score-comparable
        # (vector cosine, BM25 score, graph budget live on different scales), so
        # a single global OOD gate (R7) mis-calibrates at least three of them.
        # recall.py reads the matching RECALL_ARM_<NAME>_MIN_SCORE env var
        # directly (it runs as a standalone uv script); these keys are the
        # declarative surface for hooks/tools that wire its environment. 0
        # disables a given arm's floor. Defaults below ship from calibration
        # (`reflect calibrate-thresholds`).
        "REFLECT_RECALL_ARM_VECTOR_MIN_SCORE": (
            ["recall", "arm", "vector", "min_score"], float,
        ),
        "REFLECT_RECALL_ARM_BM25_MIN_SCORE": (
            ["recall", "arm", "bm25", "min_score"], float,
        ),
        "REFLECT_RECALL_ARM_GRAPH_MIN_SCORE": (
            ["recall", "arm", "graph", "min_score"], float,
        ),
        "REFLECT_RECALL_ARM_TEMPORAL_MIN_SCORE": (
            ["recall", "arm", "temporal", "min_score"], float,
        ),
    }

    for env_key, (path_keys, cast) in env_map.items():
        raw = getenv(env_key)
        if raw is None:
            continue

        # Cast the raw string to the expected type
        if env_key == "REFLECT_SYNC_EXCLUDE_PROJECTS":
            value: Any = split_exclude_names(raw)
        elif cast is list:
            value = [s.strip() for s in raw.split(",") if s.strip()]
        elif cast is bool:
            value = raw.strip().lower() not in {"0", "false", "no", "off", ""}
        elif cast is int:
            value = int(raw)
        elif cast is float:
            value = float(raw)
        else:
            value = raw

        # Walk the nested dict and set the leaf
        node = cfg
        for k in path_keys[:-1]:
            node = node.setdefault(k, {})
        node[path_keys[-1]] = value

    return cfg


# ---------------------------------------------------------------------------
# Defaults (used when no TOML file is present at all)
# ---------------------------------------------------------------------------

_BUILTIN_DEFAULTS: dict[str, Any] = {
    # M4: active reflect mode (references/modes/{id}.json, parent--override
    # inheritance via mode_loader.py). The default `engineering` mode is the
    # historical taxonomy expressed declaratively — zero behaviour change.
    "mode": "engineering",
    "storage": {
        "db_path": "~/.reflect/reflect.db",
        "artifacts_dir": "docs/solutions",
    },
    "discovery": {
        "enabled_providers": ["claude", "codex", "gemini"],
        "staleness_days": 30,
    },
    "providers": {
        "claude": {
            "projects_dir": "~/.claude/projects",
            # Match every .md under memory/ — both the consolidated MEMORY.md
            # index AND atomic per-fact files. See reflect.toml comment.
            "memory_pattern": "*/memory/*.md",
        },
        "codex": {
            "home_dir": "~/.codex",
            "memories_dir": "~/.codex/memories",
            "agents_md": "~/.codex/AGENTS.md",
        },
        "gemini": {
            "home_dir": "~/.gemini",
            "global_md": "~/.gemini/GEMINI.md",
        },
    },
    "indexers": {
        "graphrag": {
            # Canonical CLI is `plugly-memory`. Bare name is resolved
            # through $PATH so any install location (`uv tool install plugly-memory`,
            # homebrew, etc.) works without per-machine overrides.
            "cli_path": "plugly-memory",
            "auto_sidecar": True,
        },
    },
    "policies": {
        "auto_approve_threshold": 0.8,
        "retention_days": 90,
        "max_memory_lines": 200,
    },
    "recall": {
        # R2: cross-encoder rerank (engine-side `reflect rerank`; model
        # auto-downloads to ~/.reflect/models/ on first use).
        "cross_encoder": {
            "enabled": True,
            "model": "cross-encoder/ms-marco-MiniLM-L-6-v2",
            "candidates": 20,
            "timeout_s": 60,
        },
        # R16: bounded multiplicative boost knobs. project_affinity_alpha
        # is the R8 bounded-boost α — same-project hits get 1 + α/2 (+10%
        # at the default 0.2); cross-project hits are exactly unchanged.
        # Set to 0 to disable. Soft affinity, not hard isolation.
        "boost": {
            "project_affinity_alpha": 0.2,
        },
        # R12: per-arm OOD floors (Hindsight per-strategy gating shape). Each
        # retrieval arm gates its OWN candidates by query-term coverage before
        # RRF fusion, because the arms' native scores (vector cosine, BM25,
        # graph budget) are not comparable — a single global threshold (R7)
        # mis-calibrates at least three of them. ``min_score`` is the arm's
        # floor on lexical query-term coverage ∈ [0, 1]; 0 disables the arm's
        # floor (so R7's post-fusion global gate is the only OOD control,
        # i.e. byte-identical pre-R12 behaviour). These defaults ship from
        # ``reflect calibrate-thresholds`` sampling a representative corpus:
        # the lexical-heavy arms (vector/BM25) carry a modest floor; the graph
        # arm — which expands via entity neighbourhood, not term overlap —
        # stays open so a legitimately-related but lexically-distant neighbour
        # is not dropped; the temporal arm is date-window scoped already, so it
        # keeps a light floor.
        "arm": {
            "vector": {"min_score": 0.1},
            "bm25": {"min_score": 0.15},
            "graph": {"min_score": 0.0},
            "temporal": {"min_score": 0.05},
        },
    },
    "telemetry": {
        "enabled": True,
        "log_level": "info",
    },
    # Projects whose notes never leave this machine (outbound privacy gate).
    "sync": {
        "enabled": False,
        "exclude_projects": [],
        "allow_without_gitleaks": False,
    },
}

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def load_config(*, force_reload: bool = False) -> dict[str, Any]:
    """
    Build the fully-merged config dict.

    The result is cached after the first call.  Pass *force_reload=True*
    to re-read from disk (useful in tests).
    """
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None and not force_reload:
        return _CONFIG_CACHE

    cfg = _BUILTIN_DEFAULTS.copy()
    cfg = _deep_merge(cfg, _load_toml(_plugin_default_path()))
    for user_path in reversed(user_layer_paths()):
        cfg = _deep_merge(cfg, _load_toml(user_path))
    project = _project_override_path()
    if project is not None:
        cfg = _deep_merge(cfg, _load_toml(project))
    cfg = _apply_env_overrides(cfg)

    _CONFIG_CACHE = cfg
    return cfg


def get_config() -> dict[str, Any]:
    """Convenience alias — returns cached config (loads on first access)."""
    return load_config()


def resolve_path(raw: str) -> Path:
    """Expand ``~`` and environment variables in a path string."""
    return Path(os.path.expandvars(raw)).expanduser()


# ---------------------------------------------------------------------------
# CLI — handy for debugging
# ---------------------------------------------------------------------------

def main() -> None:
    import json

    cfg = load_config(force_reload=True)
    print(json.dumps(cfg, indent=2, default=str))


if __name__ == "__main__":
    main()
