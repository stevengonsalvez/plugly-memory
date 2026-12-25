#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
# ABOUTME: Shared by the engine and the plugin writers: where sync state lives, the retry queue
# ABOUTME: for notes whose outbox commit failed, and the one-line notify a writer calls after a write.
"""Sync state folder, retry queue and writer notification (stdlib only, no network).

A writer that cannot import the engine (the plugin scripts) calls notify(note) after it
rewrote a note. With sync.enabled off that is one config read and nothing else: no process
starts. With it on, the note is queued (one small marker file) and the engine's
`sync commit` is started in the background: the writer never waits for git, so it can call
notify while it holds the notes lock. The engine clears the marker when HEAD matches the gate's
decision; until then the next successful commit retries it.

A marker holds the note path and the working folders of the writers that queued it: a
./.reflect.toml in that folder can exclude projects, and a retry from another folder must not
lose those exclusions.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

from identity_env import find_cli, getenv

MAX_CWDS = 8


def state_dir() -> Path:
    return Path(getenv("REFLECT_STATE_DIR", str(Path.home() / ".reflect"))).expanduser()


def sync_dir() -> Path:
    return state_dir() / "sync"


def pending_dir() -> Path:
    return sync_dir() / "pending"


def read_config() -> dict:
    """The outbox location and the one KB it is bound to; {} when sync was never initialised."""
    try:
        data = json.loads((sync_dir() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def bound_kb() -> Path | None:
    kb = read_config().get("kb")
    return Path(kb) if isinstance(kb, str) and kb else None


def same_kb(kb: Path) -> bool:
    bound = bound_kb()
    return bound is not None and Path(os.path.realpath(kb)) == bound


def _marker(note: Path) -> Path:
    return pending_dir() / hashlib.sha256(str(note).encode("utf-8")).hexdigest()[:24]


def _read_marker(marker: Path) -> tuple[Path | None, list[str]]:
    """(note, cwds) of a marker; (None, []) when it is torn or not ours."""
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        note = data["note"]
        cwds = data.get("cwds", [])
        if isinstance(note, str) and note and isinstance(cwds, list) and all(isinstance(c, str) for c in cwds):
            return Path(note), cwds
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None, []


def enqueue(note: Path) -> None:
    """Remember that this note still has to be committed (idempotent; adds this writer's folder)."""
    note = Path(os.path.abspath(note))
    folder = pending_dir()
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    marker = _marker(note)
    _, cwds = _read_marker(marker)
    here = os.getcwd()
    if here not in cwds:
        cwds = (cwds + [here])[-MAX_CWDS:]
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".", suffix=".tmp")   # atomic: a marker is whole or absent
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"note": str(note), "cwds": cwds}, fh)
        os.replace(tmp, marker)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def cwds_for(note: Path) -> list[str]:
    return _read_marker(_marker(Path(os.path.abspath(note))))[1]


def forget(note: Path) -> None:
    try:
        _marker(Path(os.path.abspath(note))).unlink()
    except FileNotFoundError:
        pass


def entries() -> list[tuple[Path | None, list[str]]]:
    """Every queue marker, oldest first, as (note, cwds); note is None for a torn marker."""
    try:
        markers = sorted((p for p in pending_dir().iterdir() if not p.name.startswith(".")),
                         key=lambda p: p.stat().st_mtime)
    except OSError:
        return []
    return [_read_marker(m) for m in markers]


def pending() -> list[Path]:
    """The queued notes, oldest first (torn markers are not listed; entries() counts them)."""
    return [note for note, _ in entries() if note is not None]


def notify(note: Path) -> None:
    """Tell the engine a note was rewritten. Starts nothing unless sync.enabled; never raises, never waits."""
    try:
        import reflect_config

        if not reflect_config.sync_enabled():
            return
        note = Path(os.path.abspath(note))
        kb = next((p.parent for p in note.parents if p.name == "documents"), None)
        if kb is None or not same_kb(kb):
            return
    except Exception:  # noqa: BLE001  (a broken config reads as off)
        return
    try:
        enqueue(note)                       # first: whatever happens next, the note is not forgotten
        engine = find_cli()
        if engine is None:
            return
        subprocess.Popen([engine, "sync", "commit", "--kb", str(kb), str(note)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:  # noqa: BLE001  (the write is already saved; the marker keeps the note queued)
        pass
