#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
# ABOUTME: Note lifecycle lives in the notes: retire/supersede write a tombstone
# ABOUTME: (`status`, `superseded_by`) into the note; reflect.db follows the notes.
"""Tombstones in notes, and rebuilding reflect.db lifecycle from them.

The notes in documents/ are the source of truth for whether a learning is live,
superseded or retired. reflect.db keeps the volatile counters (recall_count,
helpful_count, ...) and a copy of the lifecycle that this module re-derives:

* :func:`tombstone_learning` is called when the DB retires or supersedes a
  learning; it writes `status` (and `superseded_by: <uid>`) into the note whose
  **exact uid** is known for that learning. The note file is never deleted. A
  learning with no such note is not guessed at (no match by the old shared id, no
  following of `superseded_by`): its retirement stays pending and is listed.
* :func:`rebuild_lifecycle` copies every tombstone found in the notes onto the
  matching DB rows. It only moves a row toward retired, never back, so a DB-only
  retirement from before notes carried tombstones is kept.

A retirement is first written into the DB in the same transaction as the retirement
(:func:`stage_pending`), then the note is written, then the row is cleared only if it is
still the same request (:func:`finish_pending`). A kill at any point loses nothing.

Stdlib only (no YAML): the keys are read by `okf_profile.read_top_level_keys`, the one reader
the engine uses too, which refuses a note it cannot read with certainty.

    python note_lifecycle.py rebuild [--db reflect.db] [--learnings ~/.learnings]
    python note_lifecycle.py pending [--db reflect.db] [--learnings ~/.learnings] [--rebind] [--retry] [--drop ID]
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _filelock  # noqa: E402
import okf_profile  # noqa: E402

TOMBSTONE_STATUSES = ("superseded", "retired")
_PENDING_DDL = """CREATE TABLE IF NOT EXISTS note_tombstone_pending (
    learning_id TEXT PRIMARY KEY, status TEXT NOT NULL, superseded_by_learning_id TEXT,
    docs_dir TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
    request_id TEXT NOT NULL DEFAULT '', seen_state TEXT NOT NULL DEFAULT '',
    note_uid TEXT NOT NULL DEFAULT '')"""
# One lock for every writer of a KB's notes; engine side: reflect_kb.note_identity.LOCK_NAME.
LOCK_NAME = ".notes-write.lock"
LOCK_WAIT_S = 10.0
read_keys = okf_profile.read_top_level_keys
_KEYS = ("uid", "id", "content_hash", "status", "superseded_by")


class TombstoneWriteError(OSError):
    """The note could not be written; the retirement must be kept and tried again."""


class NoteChangedError(TombstoneWriteError):
    """The note's bytes changed between the last read and the replace (an editor saved): not overwritten."""


class UnresolvedNote(TombstoneWriteError):
    """No note of a known uid for the learning (yet). Only a change in the folder can fix it, so the
    retry waits for one (`pending --retry` forces a look)."""


def lock_path(docs_dir: Path) -> Path:
    """The lock belongs to the resolved folder, so a symlinked documents/ and its target share it."""
    return Path(docs_dir).resolve().parent / LOCK_NAME


@contextmanager
def _kb_write_lock(docs_dir: Path):
    """The KB write lock shared with add and migrate-ids (same helper, vendored from the engine);
    a busy lock raises TombstoneWriteError."""
    with open(lock_path(docs_dir), "a+") as handle:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                _filelock.lock(handle, blocking=False)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TombstoneWriteError("the notes folder is locked by another writer") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            _filelock.unlock(handle)


# Ledger statuses that already mean "not live"; a rebuild leaves these rows alone.
_DB_RETIRED = ("superseded", "reverted", "archived", "rejected")


def documents_dir() -> Path:
    """Where notes live: $REFLECT_LEARNINGS_DIR (the hooks' override), else $GLOBAL_LEARNINGS_PATH/documents."""
    custom = os.environ.get("REFLECT_LEARNINGS_DIR")
    if custom:
        return Path(custom).expanduser().resolve()
    home = os.environ.get("GLOBAL_LEARNINGS_PATH")
    return ((Path(home).expanduser() if home else Path.home() / ".learnings") / "documents").resolve()


def _notes(docs_dir: Path, strict: bool = False):
    """(path, text) for every *.md. Lenient (rebuild): an unreadable note is skipped. Strict (retire):
    an unreadable folder listing or note raises TombstoneWriteError, because the unreadable file
    could be the one meant and "no note" would then lose the retirement."""
    try:
        names = sorted(n for n in os.listdir(docs_dir) if n.endswith(".md"))
    except OSError as exc:
        if strict:
            raise TombstoneWriteError(f"cannot list the notes folder: {exc}") from exc
        return
    for name in names:
        path = Path(docs_dir) / name
        if not path.is_file() or path.is_symlink():    # a link would become a plain file when replaced
            continue
        try:
            yield path, path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            if strict:
                raise TombstoneWriteError(f"cannot read {name}: {exc}") from exc


def _keys_of(path: Path, text: str) -> dict[str, str]:
    """The note's lifecycle keys; a note they cannot be read from with certainty keeps the retirement pending."""
    try:
        return read_keys(text, *_KEYS)
    except ValueError as exc:
        raise TombstoneWriteError(f"{path.name}: its keys cannot be read safely ({exc})") from exc


def _read_note(path: Path) -> tuple[str, dict[str, str]]:
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TombstoneWriteError(f"cannot read {path.name}: {exc}") from exc
    return text, _keys_of(path, text)


def _sync_dir(folder: Path) -> None:
    """fsync the folder so the rename survives a crash (best effort where a folder cannot be opened)."""
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write(path: Path, text: str, expect: Optional[bytes] = None) -> None:
    """Replace the note atomically through a new, randomly named temp file (never one that exists,
    never through a link) beside it, then sync the folder. With `expect` (the bytes the new text was
    made from) the file is compared right before the replace; NoteChangedError if an editor saved."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        shutil.copymode(path, tmp)
        if expect is not None and path.read_bytes() != expect:
            raise NoteChangedError(f"{path.name} changed while it was being rewritten")
        os.replace(tmp, path)
        _sync_dir(path.parent)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def tombstone(path: Path, status: str, superseded_by: Optional[str] = None) -> bool:
    """Write the tombstone into the note. True when the file changed."""
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    new = okf_profile.tombstone_text(text, status=status, superseded_by=superseded_by)
    if new == text:
        return False
    _write(path, new, expect=raw)
    try:
        import sync_queue

        sync_queue.notify(path)    # an edit like any other: the outbox commit never blocks or undoes the write
    except Exception:  # noqa: BLE001
        pass
    return True


def _is_tombstoned(text: str) -> bool:
    keys = read_keys(text, "status", "superseded_by")
    return okf_profile.is_tombstone(keys.get("status"), keys.get("superseded_by"))


def _inside(docs_dir: Path, path: Path) -> bool:
    try:
        return docs_dir.resolve() in path.resolve().parents
    except OSError:
        return False


def _find_uid(docs_dir: Path, uid: str) -> Optional[Path]:
    """The one note carrying exactly this uid (None when none; several is UnresolvedNote). A note that
    cannot be read could be it: TombstoneWriteError."""
    found = [path for path, text in _notes(docs_dir, strict=True)
             if uid in text and _keys_of(path, text).get("uid") == uid]
    if len(found) > 1:
        raise UnresolvedNote("several notes carry this uid, so none is the one meant")
    return found[0] if found else None


def _carrying(docs_dir: Path, key: str) -> int:
    """How many notes carry `key` as their id, content_hash or uid (an unreadable note raises)."""
    count = 0
    for path, text in _notes(docs_dir, strict=True):
        if key in text:
            keys = _keys_of(path, text)
            if key in (keys.get("id"), keys.get("content_hash"), keys.get("uid")):
                count += 1
    return count


def _note_for_row(row: sqlite3.Row, docs_dir: Path, bound_uid: str = "") -> Optional[Path]:
    """The one note whose uid is known for this learning, or None.

    Either the note at the row's `artifact_path` (inside this folder, a regular file, carrying the
    row's id), or the note whose uid is the row's `content_hash`. A row that names the note by a legacy
    id or content hash is bound only when exactly one note in the folder carries it; a note at the path
    whose uid is not the `bound_uid` this retirement was made for is not the one meant. Never a note
    found by a shared old id, never one reached through `superseded_by`. A note that is the one meant
    but has no uid yet keeps the retirement pending (`reflect migrate-ids` gives it one).
    """
    wanted = str(row["content_hash"] or "")
    artifact = Path(str(row["artifact_path"] or "")).expanduser()
    if (wanted and str(artifact).endswith(".md") and artifact.is_file() and not artifact.is_symlink()
            and _inside(docs_dir, artifact)):
        _, keys = _read_note(artifact)
        uid = keys.get("uid", "")
        if wanted in (keys.get("id"), keys.get("content_hash"), uid):
            if not okf_profile.is_uid(uid):
                raise UnresolvedNote(f"{artifact.name} has no uid yet (run reflect migrate-ids)")
            if wanted != uid and _carrying(docs_dir, wanted) != 1:
                raise UnresolvedNote("several notes carry this id, so none is the one meant")
            if bound_uid and uid != bound_uid:
                raise UnresolvedNote(f"{artifact.name} is not the note this retirement was made for")
            if _find_uid(docs_dir, uid) is None:      # exactly one note may carry it (several raises)
                raise UnresolvedNote(f"{artifact.name} is not found by its uid")
            return artifact.resolve()
    if okf_profile.is_uid(wanted):
        return _find_uid(docs_dir, wanted)
    return None


# ---------------------------------------------------------------------------
# Pending retirements
# ---------------------------------------------------------------------------


def _has_pending_table(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'note_tombstone_pending'").fetchone() is not None


def pending_count(conn: sqlite3.Connection) -> int:
    if not _has_pending_table(conn):
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM note_tombstone_pending").fetchone()[0])


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _folder_state(folder: Path) -> str:
    """A cheap fingerprint of the folder (identity and mtime): any note added, replaced or removed changes it."""
    try:
        st = os.stat(folder)
    except OSError:
        return ""
    return f"{st.st_ino}:{st.st_mtime_ns}"


def stage_pending(conn: sqlite3.Connection, learning_id: str, status: str,
                  superseded_by_learning_id: Optional[str], docs_dir: Path) -> str:
    """Record the note write still to do, inside the caller's open transaction (no commit here), so a
    kill after the DB commit and before the note write loses nothing. Returns the request id."""
    conn.execute(_PENDING_DDL)
    request_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO note_tombstone_pending "
        "(learning_id, status, superseded_by_learning_id, docs_dir, error, attempts, request_id, "
        "seen_state, note_uid) VALUES (?, ?, ?, ?, '', 0, ?, '', ?) "
        "ON CONFLICT(learning_id) DO UPDATE SET "
        "status = excluded.status, superseded_by_learning_id = excluded.superseded_by_learning_id, "
        "docs_dir = excluded.docs_dir, error = '', attempts = 0, request_id = excluded.request_id, "
        "seen_state = '', note_uid = excluded.note_uid",
        (learning_id, status, superseded_by_learning_id, str(_resolved(docs_dir)), request_id,
         _bound_uid(conn, learning_id, _resolved(docs_dir))))
    return request_id


def _bound_uid(conn: sqlite3.Connection, learning_id: str, docs_dir: Path) -> str:
    """The uid of the note the learning is bound to right now ('' when it cannot be told yet): the
    retirement is then only ever written to that note, whatever sits at the path later."""
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, title, content_hash, artifact_path FROM learnings WHERE id = ?", (learning_id,)).fetchone()
        note = _note_for_row(row, docs_dir) if row else None
        return _read_note(note)[1].get("uid", "") if note else ""
    except (TombstoneWriteError, OSError, sqlite3.Error):
        return ""


def finish_pending(conn: sqlite3.Connection, learning_id: str, request_id: str,
                   docs_dir: Optional[Path] = None, *, skip_if_unchanged: bool = False) -> bool:
    """Do the note write of one staged request; True when the note is now written.

    The request, the learning's status and the note are all read inside one critical section: the KB
    write lock plus a database write transaction (BEGIN IMMEDIATE), so an approval cannot slip in between
    the check and the write. The row is cleared in that same transaction, only while it is still that same
    request (a newer request is never cleared by an older one), after the note and its folder are synced.
    A learning that is no longer retired (approved again meanwhile) gets no tombstone and its row is
    cleared. A row with no stored folder uses `docs_dir`. With `skip_if_unchanged`, a row that failed for
    want of a note of a known uid is not looked at again until the folder changed.
    """
    row = conn.execute(
        "SELECT docs_dir, seen_state FROM note_tombstone_pending WHERE learning_id = ? AND request_id = ?",
        (learning_id, request_id)).fetchone()
    if row is None:
        return False
    folder = Path(row[0]) if row[0] else _resolved(docs_dir or documents_dir())
    if skip_if_unchanged and row[1] and row[1] == _folder_state(folder):
        return False
    try:
        outcome = _apply_request(conn, learning_id, request_id, folder)
    except TombstoneWriteError as exc:
        state = _folder_state(folder) if isinstance(exc, UnresolvedNote) else ""
        with conn:
            conn.execute(
                "UPDATE note_tombstone_pending SET error = ?, attempts = attempts + 1, seen_state = ? "
                "WHERE learning_id = ? AND request_id = ?", (str(exc)[:200], state, learning_id, request_id))
        return False
    return outcome in ("tombstoned", "no-note")


def _apply_request(conn: sqlite3.Connection, learning_id: str, request_id: str, folder: Path) -> str:
    if not folder.is_dir():
        raise TombstoneWriteError(f"notes folder is missing: {folder}")
    try:
        with _kb_write_lock(folder):
            began = not conn.in_transaction
            if began:
                conn.execute("BEGIN IMMEDIATE")
            try:
                req = conn.execute(
                    "SELECT status, superseded_by_learning_id, note_uid FROM note_tombstone_pending "
                    "WHERE learning_id = ? AND request_id = ?", (learning_id, request_id)).fetchone()
                if req is None:
                    outcome = "gone"
                else:
                    outcome = tombstone_learning(
                        conn, learning_id, req[0], req[1], folder, req[2] or "", locked=True)
                    conn.execute("DELETE FROM note_tombstone_pending WHERE learning_id = ? AND request_id = ?",
                                 (learning_id, request_id))
                if began:
                    conn.commit()
                return outcome
            except BaseException:
                if began:
                    conn.rollback()
                raise
    except TombstoneWriteError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise TombstoneWriteError(str(exc)) from exc


def retry_pending(conn: sqlite3.Connection, docs_dir: Optional[Path] = None, *, force: bool = False) -> int:
    """Try every kept retirement again; returns how many are now written.

    A row acts only on the folder it was made for AND that is this one (`docs_dir`, else the configured
    folder): a database that was restored or copied from elsewhere never makes this write into a path
    stored inside it. Such rows are set aside, untouched, and listed by :func:`pending_rows`. A row that
    found no note of a known uid is not looked at again (no folder read, no lock) until the folder
    changed, unless `force`.
    """
    if not _has_pending_table(conn):     # never create the table just to look: exports must round-trip
        return 0
    here = _resolved(docs_dir or documents_dir())
    rows = conn.execute("SELECT learning_id, docs_dir, request_id FROM note_tombstone_pending").fetchall()
    done = 0
    for learning_id, stored, request_id in rows:
        if stored and _resolved(stored) != here:
            continue
        if finish_pending(conn, learning_id, request_id, here, skip_if_unchanged=not force):
            done += 1
    return done


def drop_pending(conn: sqlite3.Connection, learning_id: str) -> int:
    """The owner gives up on one kept retirement (its note will never be written)."""
    if not _has_pending_table(conn):
        return 0
    with conn:
        return conn.execute("DELETE FROM note_tombstone_pending WHERE learning_id = ?", (learning_id,)).rowcount


def pending_rows(conn: sqlite3.Connection, docs_dir: Optional[Path] = None) -> list[dict[str, Any]]:
    """Every kept retirement, with why it is still kept and whether it is set aside for another folder."""
    if not _has_pending_table(conn):
        return []
    here = _resolved(docs_dir or documents_dir())
    out = []
    for lid, status, sup, stored, error, attempts in conn.execute(
            "SELECT learning_id, status, superseded_by_learning_id, docs_dir, error, attempts "
            "FROM note_tombstone_pending ORDER BY learning_id"):
        aside = bool(stored) and _resolved(stored) != here
        out.append({"learning_id": lid, "status": status, "superseded_by": sup, "folder": stored,
                    "set_aside": aside, "error": error, "attempts": attempts})
    return out


def rebind_pending(conn: sqlite3.Connection, docs_dir: Optional[Path] = None) -> int:
    """The owner's explicit choice: point every set-aside retirement at this folder."""
    if not _has_pending_table(conn):
        return 0
    here = _resolved(docs_dir or documents_dir())
    moved = [r["learning_id"] for r in pending_rows(conn, here) if r["set_aside"]]
    with conn:
        for lid in moved:
            conn.execute("UPDATE note_tombstone_pending SET docs_dir = ? WHERE learning_id = ?", (str(here), lid))
    return len(moved)


def tombstone_learning(
    conn: sqlite3.Connection,
    learning_id: str,
    status: str,
    superseded_by_learning_id: Optional[str] = None,
    docs_dir: Optional[Path] = None,
    bound_uid: str = "",
    *,
    locked: bool = False,
) -> str:
    """Tombstone the note whose exact uid is known for a DB learning.

    Returns "tombstoned" (written, or the note already was one), "no-note" when the learning is not in
    the DB any more, or "revived" when it is no longer retired (approved again meanwhile): nothing is
    written. Raises TombstoneWriteError for everything else that left the note unwritten, so the
    retirement stays pending: the folder is missing or unlistable, no note of a known uid is found for the
    learning (or for the learning that replaces it, or the note at its path is not the `bound_uid` one),
    a note cannot be read, a write fails, or the notes lock is busy. `locked` means the caller already
    holds the KB write lock.
    """
    docs_dir = docs_dir or documents_dir()
    if not docs_dir.is_dir():
        raise TombstoneWriteError(f"notes folder is missing: {docs_dir}")
    try:
        conn.row_factory = sqlite3.Row
        # Pick the note under the lock: one written by whoever held it before us is seen.
        with (contextlib.nullcontext() if locked else _kb_write_lock(docs_dir)):
            columns = "id, title, content_hash, artifact_path"
            row = conn.execute(
                f"SELECT {columns}, status AS lifecycle_status, is_latest FROM learnings WHERE id = ?",
                (learning_id,)).fetchone()
            if row is None:
                return "no-note"
            if row["lifecycle_status"] not in _DB_RETIRED and row["is_latest"]:
                return "revived"
            note = _note_for_row(row, docs_dir, bound_uid)
            if note is None:
                links = sum(1 for n in os.listdir(docs_dir) if n.endswith(".md") and (docs_dir / n).is_symlink())
                raise UnresolvedNote("no note with a known uid for this learning"
                                     + (f" ({links} symlinked notes are skipped)" if links else ""))
            live_uid = None
            if superseded_by_learning_id:
                live_row = conn.execute(
                    f"SELECT {columns} FROM learnings WHERE id = ?", (superseded_by_learning_id,)).fetchone()
                live_note = _note_for_row(live_row, docs_dir) if live_row else None
                if live_note is None:
                    raise UnresolvedNote("the replacing learning has no note with a known uid")
                if live_note != note:
                    live_uid = _read_note(live_note)[1].get("uid")
            text, _ = _read_note(note)
            if not _is_tombstoned(text):
                tombstone(note, status, live_uid)
        return "tombstoned"
    except TombstoneWriteError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, sqlite3.Error) as exc:
        raise TombstoneWriteError(str(exc)) from exc


def rebuild_lifecycle(conn: sqlite3.Connection, docs_dir: Optional[Path] = None) -> dict[str, int]:
    """Copy the notes' tombstones onto reflect.db rows (rows only move toward retired).

    A row whose id/content_hash a live note still carries is skipped: copies sharing an id
    must not retire the learning while one is live.
    """
    docs_dir = docs_dir or documents_dir()
    conn.row_factory = sqlite3.Row
    retry_pending(conn, docs_dir)
    rows = conn.execute(
        "SELECT id, content_hash, status, is_latest, superseded_by_learning_id FROM learnings"
    ).fetchall()
    by_hash: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        if row["content_hash"]:
            by_hash.setdefault(row["content_hash"], []).append(row)

    notes: list[dict[str, str]] = []
    live_keys: set[str] = set()   # ids a live (non-tombstoned) note still carries
    rows_by_uid: dict[str, dict[str, sqlite3.Row]] = {}   # note uid -> the distinct rows it maps to
    notes_with_uid: dict[str, int] = {}
    for _, text in _notes(docs_dir):
        try:
            meta = read_keys(text, *_KEYS)
        except ValueError:
            continue    # a note that cannot be read with certainty says nothing
        keys = {meta.get("id", ""), meta.get("content_hash", ""), meta.get("uid", "")} - {""}
        if okf_profile.is_tombstone(meta.get("status"), meta.get("superseded_by")):
            notes.append(meta)
        else:
            live_keys |= keys
        if meta.get("uid"):
            notes_with_uid[meta["uid"]] = notes_with_uid.get(meta["uid"], 0) + 1
            for h in keys:
                for r in by_hash.get(h, []):
                    rows_by_uid.setdefault(meta["uid"], {})[r["id"]] = r

    summary = {"tombstoned_notes": len(notes), "rows_updated": 0, "rows_unmatched": 0, "rows_ambiguous": 0}
    with conn:
        for meta in notes:
            targets = [r for h in (meta.get("id", ""), meta.get("content_hash", ""), meta.get("uid", ""))
                       if h not in live_keys for r in by_hash.get(h, [])]
            if not targets:
                summary["rows_unmatched"] += 1
                continue
            superseded = meta.get("status") == "superseded" or bool(meta.get("superseded_by"))
            status = "superseded" if superseded else "reverted"
            # The successor is found by its uid alone, and only when that uid names one note and one row;
            # anything else is left as it is and reported (rows_ambiguous).
            successor_uid = meta.get("superseded_by", "")
            candidates = list(rows_by_uid.get(successor_uid, {}).values()) if successor_uid else []
            if successor_uid and (notes_with_uid.get(successor_uid, 0) > 1 or len(candidates) > 1):
                summary["rows_ambiguous"] += 1
                continue
            live = candidates[0] if candidates else None
            for row in targets:
                if row["status"] in _DB_RETIRED and not row["is_latest"]:
                    continue
                conn.execute(
                    "UPDATE learnings SET status = ?, is_latest = 0, "
                    "superseded_by_learning_id = COALESCE(?, superseded_by_learning_id) WHERE id = ?",
                    (status, live["id"] if live and live["id"] != row["id"] else None, row["id"]),
                )
                summary["rows_updated"] += 1
    summary["pending"] = pending_count(conn)
    return summary


def _connect(args: argparse.Namespace) -> tuple[sqlite3.Connection, Path]:
    docs = Path(args.learnings).expanduser() / "documents" if args.learnings else documents_dir()
    if args.db:
        return sqlite3.connect(args.db), docs
    import reflect_db

    return reflect_db.get_conn(), docs


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="note_lifecycle.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, help_ in (("rebuild", "copy note tombstones onto reflect.db rows"),
                        ("pending", "list the retirements still waiting for their note")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--db", default=None, help="reflect.db path (default: the configured one)")
        p.add_argument("--learnings", default=None, help="KB home holding documents/ (default: ~/.learnings)")
        if name == "pending":
            p.add_argument("--rebind", action="store_true",
                           help="point retirements set aside for another folder at this one")
            p.add_argument("--retry", action="store_true",
                           help="look again now, even where the folder has not changed")
            p.add_argument("--drop", metavar="LEARNING_ID", default=None,
                           help="give up on one kept retirement (its note is never written)")
    args = ap.parse_args(argv)

    conn, docs = _connect(args)
    if args.cmd == "rebuild":
        print(" ".join(f"{k}={v}" for k, v in rebuild_lifecycle(conn, docs).items()))
        return 0
    if args.rebind:
        print(f"rebound={rebind_pending(conn, docs)}")
    if args.drop:
        print(f"dropped={drop_pending(conn, args.drop)}")
    if args.retry:
        print(f"written={retry_pending(conn, docs, force=True)}")
    rows = pending_rows(conn, docs)
    print(f"pending={len(rows)}")
    for r in rows:
        print(f"{r['learning_id']} {r['status']} {'set-aside ' if r['set_aside'] else ''}attempts={r['attempts']} {r['error']}".rstrip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
