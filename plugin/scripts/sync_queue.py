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
writer: it is resolved once, when the outbox is initialised, and stored in policy.json beside the
queue; commit paths read only that file. A project-level setting or REFLECT_SYNC_EXCLUDE_PROJECTS
makes them refuse, and the refusal is recorded here so `sync status` shows it. A note whose edit was
refused has its marker suspended, so no other writer's retry commits it.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import NamedTuple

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


def _read_marker(marker: Path) -> tuple[Path | None, str, bool]:
    """(note, stamp, suspended) of a marker; (None, "", False) when it is torn or not ours."""
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        note, stamp = data["note"], data["stamp"]
        if isinstance(note, str) and note and isinstance(stamp, str) and stamp:
            return Path(note), stamp, data.get("suspended") is True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None, "", False


def _write_marker(note: Path, stamp: str, suspended: bool) -> None:
    fd, tmp = tempfile.mkstemp(dir=pending_dir(), prefix=".", suffix=".tmp")   # a marker is whole or absent
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"note": str(note), "stamp": stamp, "suspended": suspended}, fh)
        os.replace(tmp, _marker(note))
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def enqueue(note: Path, keep_suspended: bool = False) -> None:
    """Remember that this note still has to be committed (idempotent; a new stamp each time, armed).
    keep_suspended: a retry of a failed step must not arm a marker a refusal has suspended."""
    note = Path(os.path.abspath(note))
    with _QueueLock():
        if keep_suspended and _read_marker(_marker(note))[2]:
            return
        _write_marker(note, uuid.uuid4().hex, False)


def suspend(note: Path) -> None:
    """A refused edit of an already queued note: keep its marker but stop every retry from committing it.
    Only a reconcile under a valid policy (rearm_all) arms it again."""
    note = Path(os.path.abspath(note))
    with _QueueLock():
        known, _, _ = _read_marker(_marker(note))
        if known is not None:
            _write_marker(note, uuid.uuid4().hex, True)   # a new stamp: no commit that read the old one can delete it


class Superseded(Exception):
    """The note's marker changed after the commit was checked: publish nothing."""


@contextlib.contextmanager
def publishing(note: Path, stamp: str):
    """Hold the queue lock while a commit is published, after checking the stamp under it. A refusal
    (suspend) or a newer write (enqueue) waits for the commit to finish, so there is no gap between
    "checked" and "committed" for it to land in. Raises Superseded when the stamp has changed."""
    with _QueueLock():
        if _read_marker(_marker(Path(os.path.abspath(note))))[1] != stamp:
            raise Superseded
        yield


def claim(note: Path, require_armed: bool) -> str | None:
    """Read, in one step under the queue lock, whether a commit may go ahead and the stamp it must clear.

    Returns the marker's stamp ("" when the note has no marker), or None when require_armed is set and
    the marker is missing or suspended. The stamp is what forget() later compares, and what a commit
    re-checks just before it publishes, so the version that was checked is the version that is committed."""
    with _QueueLock():
        known, stamp, suspended = _read_marker(_marker(Path(os.path.abspath(note))))
    if require_armed and (known is None or suspended):
        return None
    return stamp


def is_armed(note: Path) -> bool:
    """Is the note's marker there and not suspended right now?"""
    with _QueueLock():
        known, _, suspended = _read_marker(_marker(Path(os.path.abspath(note))))
    return known is not None and not suspended


def rearm_all() -> None:
    with _QueueLock():
        try:
            markers = [p for p in pending_dir().iterdir() if not p.name.startswith(".")]
        except OSError:
            return
        for marker in markers:
            note, stamp, suspended = _read_marker(marker)
            if note is not None and suspended:
                _write_marker(note, stamp, False)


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


NOTICES = {
    "project": "project-level sync settings are not used; put them in the user config",
    "env": "REFLECT_SYNC_EXCLUDE_PROJECTS is per process and is not used for commits; "
           "put sync exclusions in the user config",
    "config": "the sync config cannot be read",
}
_told: set[str] = set()


def notice(kind: str) -> str:
    return f"sync: note not committed to the outbox: {NOTICES.get(kind, kind)} (see sync status)"


def record_refusal(kind: str) -> None:
    """Remember that a write was not committed and why (a reason class and a count, nothing else)."""
    path = sync_dir() / "refusal.json"
    with _QueueLock():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data = {"reason": kind, "count": int(data.get("count", 0)) + 1 if isinstance(data, dict) else 1,
                "gen": uuid.uuid4().hex,
                "last": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")}
        fd, tmp = tempfile.mkstemp(dir=sync_dir(), prefix=".refusal.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, path)
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)


def read_refusal() -> dict | None:
    try:
        data = json.loads((sync_dir() / "refusal.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("reason") else None


def refusal_gen() -> str:
    """A token that changes with every recorded refusal ("" when there is none)."""
    return str((read_refusal() or {}).get("gen", ""))


def clear_refusal(expected_gen: str | None = None) -> None:
    """Forget the recorded refusal; with a generation, only if no refusal arrived since it was read."""
    with _QueueLock():
        if expected_gen is not None and refusal_gen() != expected_gen:
            return
        try:
            (sync_dir() / "refusal.json").unlink()
        except FileNotFoundError:
            pass


def tell_once(kind: str) -> None:
    """Say on stderr, once per process, that a note was not committed."""
    if kind not in _told:
        _told.add(kind)
        print(notice(kind), file=sys.stderr)


class Entry(NamedTuple):
    note: Path | None          # None: a torn marker
    suspended: bool


def entries() -> list[Entry]:
    """Every queue marker, oldest first."""
    try:
        markers = sorted((p for p in pending_dir().iterdir() if not p.name.startswith(".")),
                         key=lambda p: p.stat().st_mtime)
    except OSError:
        return []
    return [Entry(r[0], r[2]) for r in map(_read_marker, markers)]


def pending() -> list[Path]:
    """The notes a retry may commit, oldest first (no torn or suspended marker; entries() counts those)."""
    return [e.note for e in entries() if e.note is not None and not e.suspended]


# ---------------------------------------------------------------------------
# The stored sync policy: resolved once at init, read by every commit path
# ---------------------------------------------------------------------------


def policy_path() -> Path:
    return sync_dir() / "policy.json"


def policy_hash(exclude_projects: list[str], allow_without_gitleaks: bool) -> str:
    body = json.dumps({"allow_without_gitleaks": bool(allow_without_gitleaks),
                       "exclude_projects": sorted(exclude_projects)}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def write_policy(exclude_projects: list[str], allow_without_gitleaks: bool, sources: list[str]) -> dict:
    data = {"exclude_projects": sorted(exclude_projects), "allow_without_gitleaks": bool(allow_without_gitleaks),
            "sources": sources, "hash": policy_hash(exclude_projects, allow_without_gitleaks)}
    sync_dir().mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=sync_dir(), prefix=".policy.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, policy_path())
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    return data


def read_policy() -> dict:
    """The stored policy; ValueError when it is missing, damaged or its hash does not match."""
    try:
        data = json.loads(policy_path().read_text(encoding="utf-8"))
        names, allow = data["exclude_projects"], data["allow_without_gitleaks"]
        if (isinstance(names, list) and all(isinstance(n, str) for n in names) and isinstance(allow, bool)
                and data["hash"] == policy_hash(names, allow)):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise ValueError("the stored sync policy is missing or damaged")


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
        refusal = reflect_config.sync_refusal()
        if refusal is None:
            try:
                read_policy()
            except ValueError:
                refusal = ("config", "")
        if refusal is not None:
            record_refusal(refusal[0])
            suspend(note)                   # an already queued copy must not be committed by a later retry
            tell_once(refusal[0])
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
