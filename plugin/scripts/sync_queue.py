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
starts. With it on, the engine's `sync commit` runs; if that cannot run or fails, the note is
queued as a marker file and the next successful commit retries it. The write itself is
never blocked or undone.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from identity_env import find_cli, getenv

NOTIFY_TIMEOUT_S = 60


def state_dir() -> Path:
    return Path(getenv("REFLECT_STATE_DIR", str(Path.home() / ".reflect"))).expanduser()


def sync_dir() -> Path:
    return state_dir() / "sync"


def pending_dir() -> Path:
    return sync_dir() / "pending"


def _marker(note: Path) -> Path:
    return pending_dir() / hashlib.sha256(str(note).encode("utf-8")).hexdigest()[:24]


def enqueue(note: Path) -> None:
    """Remember that this note still has to be committed to the outbox (idempotent)."""
    note = Path(os.path.abspath(note))
    folder = pending_dir()
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    marker = _marker(note)
    marker.write_text(str(note) + "\n", encoding="utf-8")
    marker.chmod(0o600)


def forget(note: Path) -> None:
    try:
        _marker(Path(os.path.abspath(note))).unlink()
    except FileNotFoundError:
        pass


def pending() -> list[Path]:
    """The queued notes, oldest first."""
    try:
        markers = sorted(pending_dir().iterdir(), key=lambda p: p.stat().st_mtime)
    except OSError:
        return []
    notes: list[Path] = []
    for marker in markers:
        try:
            text = marker.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            notes.append(Path(text))
    return notes


def notify(note: Path) -> None:
    """Tell the engine a note was rewritten. Starts nothing unless sync.enabled; never raises."""
    try:
        import reflect_config

        if not reflect_config.sync_enabled():
            return
        note = Path(os.path.abspath(note))
        kb = next((p.parent for p in note.parents if p.name == "documents"), None)
        if kb is None:
            return
    except Exception:  # noqa: BLE001  (a broken config reads as off)
        return
    try:
        engine = find_cli()
        if engine is None:
            raise OSError("engine not found")
        done = subprocess.run([engine, "sync", "commit", "--kb", str(kb), str(note)],
                              capture_output=True, timeout=NOTIFY_TIMEOUT_S, check=False)
        if done.returncode != 0:
            raise OSError("sync commit failed")
    except Exception:  # noqa: BLE001  (the write is already saved: queue it and go on)
        try:
            enqueue(note)
        except Exception:  # noqa: BLE001
            pass
