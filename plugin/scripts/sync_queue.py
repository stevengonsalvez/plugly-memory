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
notify while it holds the notes lock.

A marker is a record of the note path plus a stamp that changes on every enqueue. The engine
reads the stamp before it gates a note and clears the marker only if the stamp is unchanged, so a
note queued again while an older version was being committed stays queued. Enqueue and clear
take the same small lock. The sync policy does not live in the marker: it is the same for every
writer (user-level config and environment).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

import _filelock
from identity_env import find_cli, getenv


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


class _QueueLock:
    """The small lock that makes a marker's read-compare-delete and its rewrite one step."""

    def __enter__(self):
        pending_dir().mkdir(parents=True, mode=0o700, exist_ok=True)
        self.handle = open(pending_dir() / ".lock", "a+")   # closed in __exit__
        _filelock.lock(self.handle)
        return self

    def __exit__(self, *exc):
        try:
            _filelock.unlock(self.handle)
        finally:
            self.handle.close()


def _read_marker(marker: Path) -> tuple[Path | None, str]:
    """(note, stamp) of a marker; (None, "") when it is torn or not ours."""
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        note, stamp = data["note"], data["stamp"]
        if isinstance(note, str) and note and isinstance(stamp, str) and stamp:
            return Path(note), stamp
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None, ""


def enqueue(note: Path) -> None:
    """Remember that this note still has to be committed (idempotent; a new stamp each time)."""
    note = Path(os.path.abspath(note))
    with _QueueLock():
        fd, tmp = tempfile.mkstemp(dir=pending_dir(), prefix=".", suffix=".tmp")   # a marker is whole or absent
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"note": str(note), "stamp": uuid.uuid4().hex}, fh)
            os.replace(tmp, _marker(note))
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)


def stamp_for(note: Path) -> str:
    """The stamp of this note's marker now ("" when it has none). Read it before gating the note."""
    return _read_marker(_marker(Path(os.path.abspath(note))))[1]


def forget(note: Path, stamp: str | None = None) -> None:
    """Remove the note's marker. With a stamp, only if it still carries that stamp (nobody re-queued it)."""
    marker = _marker(Path(os.path.abspath(note)))
    with _QueueLock():
        if stamp is not None and _read_marker(marker)[1] != stamp:
            return
        try:
            marker.unlink()
        except FileNotFoundError:
            pass


def rotate(note: Path) -> None:
    """Move a note's marker to the back of the queue (a failing entry must not starve the ones behind it)."""
    try:
        os.utime(_marker(Path(os.path.abspath(note))))
    except OSError:
        pass


def entries() -> list[Path | None]:
    """Every queue marker, oldest first, as its note; None for a torn marker."""
    try:
        markers = sorted((p for p in pending_dir().iterdir() if not p.name.startswith(".")),
                         key=lambda p: p.stat().st_mtime)
    except OSError:
        return []
    return [_read_marker(m)[0] for m in markers]


def pending() -> list[Path]:
    """The queued notes, oldest first (torn markers are not listed; entries() counts them)."""
    return [note for note in entries() if note is not None]


def notify(note: Path) -> None:
    """Tell the engine a note was rewritten. Starts nothing unless sync.enabled; never raises, never waits."""
    try:
        import reflect_config

        if not reflect_config.sync_enabled() or reflect_config.project_sync_settings():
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
