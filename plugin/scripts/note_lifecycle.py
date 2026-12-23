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
  learning; it writes `status` (and `superseded_by: <uid>`) into the note. The
  note file is never deleted.
* :func:`rebuild_lifecycle` copies every tombstone found in the notes onto the
  matching DB rows. It only moves a row toward retired, never back, so a DB-only
  retirement from before notes carried tombstones is kept.

Stdlib only (no YAML): the keys it reads and writes are single-line scalars, and
the writer refuses anything else.

    python note_lifecycle.py rebuild [--db reflect.db] [--learnings ~/.learnings]
"""

from __future__ import annotations

import argparse
import os
import time
from contextlib import contextmanager
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _filelock  # noqa: E402
import okf_profile  # noqa: E402

TOMBSTONE_STATUSES = ("superseded", "retired")
_PENDING_DDL = """CREATE TABLE IF NOT EXISTS note_tombstone_pending (
    learning_id TEXT PRIMARY KEY, status TEXT NOT NULL, superseded_by_learning_id TEXT,
    docs_dir TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 1)"""
# One lock for every writer of a KB's notes; engine side: reflect_kb.note_identity.LOCK_NAME.
LOCK_NAME = ".notes-write.lock"
LOCK_WAIT_S = 10.0


class TombstoneWriteError(OSError):
    """The note could not be written; the retirement must be kept and tried again."""


@contextmanager
def _kb_write_lock(docs_dir: Path):
    """The KB write lock shared with add and migrate-ids (same helper, vendored from the engine);
    a busy lock raises TombstoneWriteError."""
    with open(docs_dir.parent / LOCK_NAME, "a+") as handle:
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
_KEY_LINE = re.compile(r"^([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$")


def documents_dir() -> Path:
    """Where notes live: $REFLECT_LEARNINGS_DIR (the hooks' override), else $GLOBAL_LEARNINGS_PATH/documents."""
    custom = os.environ.get("REFLECT_LEARNINGS_DIR")
    if custom:
        return Path(custom).expanduser().resolve()
    home = os.environ.get("GLOBAL_LEARNINGS_PATH")
    return ((Path(home).expanduser() if home else Path.home() / ".learnings") / "documents").resolve()


def read_keys(text: str, *keys: str) -> dict[str, str]:
    """Single-line scalar values of top-level frontmatter `keys` ('' for null/empty)."""
    lines = text.split("\n")
    if not lines or not lines[0].startswith("---"):
        return {}
    out: dict[str, str] = {}
    for line in lines[1:]:
        if line.rstrip(" \t\r") == "---":
            break
        m = _KEY_LINE.match(line.rstrip("\r"))
        if not m or m.group(1) not in keys or m.group(1) in out:
            continue
        value = m.group(2)
        if len(value) > 1 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        out[m.group(1)] = "" if value in ("null", "~") else value
    return out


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
        if not path.is_file():
            continue
        try:
            yield path, path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            if strict:
                raise TombstoneWriteError(f"cannot read {name}: {exc}") from exc


def find_note_paths(docs_dir: Path, keys: set[str], strict: bool = False) -> list[Path]:
    """Every note whose `uid`, `id` or `content_hash` is one of `keys` (folded copies share an id)."""
    keys = {k for k in keys if k}
    found: list[Path] = []
    if not keys:
        return found
    for path, text in _notes(docs_dir, strict):
        if not any(k in text for k in keys):
            continue
        if keys & set(read_keys(text, "uid", "id", "content_hash").values()):
            found.append(path)
    return found


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def ensure_uid(path: Path) -> Optional[str]:
    """The note's uid, writing a new one when it has none. None when it cannot be written."""
    try:
        text = path.read_bytes().decode("utf-8")
        have = read_keys(text, "uid").get("uid", "")
        if okf_profile.is_uid(have):
            return have
        uid = okf_profile.new_uid()
        _write(path, okf_profile.set_top_level_keys(text, {"uid": uid}))
        return uid
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def tombstone(path: Path, status: str, superseded_by: Optional[str] = None) -> bool:
    """Write the tombstone into the note. True when the file changed."""
    text = path.read_bytes().decode("utf-8")
    new = okf_profile.tombstone_text(text, status=status, superseded_by=superseded_by)
    if new == text:
        return False
    _write(path, new)
    return True


def resolve_live(docs_dir: Path, path: Path, max_hops: int = 8, strict: bool = False) -> Path:
    """`path`, or the live note its `superseded_by` chain ends at (path itself on a dead end or cycle)."""
    current, seen = path, set()
    for _ in range(max_hops):
        text = current.read_bytes().decode("utf-8")
        if not _is_tombstoned(text):
            return current
        target = read_keys(text, "superseded_by").get("superseded_by", "")
        if not okf_profile.is_uid(target) or target in seen:
            return path
        seen.add(target)
        nxt = [p for p in find_note_paths(docs_dir, {target}, strict)
               if read_keys(p.read_bytes().decode("utf-8"), "uid").get("uid") == target]
        if not nxt:
            return path
        current = nxt[0]
    return path


def _notes_for_row(row: sqlite3.Row, docs_dir: Path, strict: bool = False) -> list[Path]:
    """Every note of the learning inside `docs_dir`: its artifact (or the live note that replaced it,
    if it is the note meant) and all copies sharing its id."""
    found: list[Path] = []
    artifact = Path(str(row["artifact_path"] or "")).expanduser()
    if (str(artifact).endswith(".md") and artifact.is_file() and _inside(docs_dir, artifact)
            and _is_the_note_meant(artifact.read_bytes().decode("utf-8", "replace"), row)):
        found.append(resolve_live(docs_dir, artifact, strict=strict))
        found.append(artifact)
    found += find_note_paths(docs_dir, {str(row["content_hash"] or "")}, strict)
    return list(dict.fromkeys(p for p in found if _inside(docs_dir, p)))


def _is_tombstoned(text: str) -> bool:
    meta = read_keys(text, "status", "superseded_by")
    return okf_profile.is_tombstone(meta.get("status"), meta.get("superseded_by"))


def _inside(docs_dir: Path, path: Path) -> bool:
    try:
        return docs_dir.resolve() in path.resolve().parents
    except OSError:
        return False


def _is_the_note_meant(text: str, row: sqlite3.Row) -> bool:
    """The note carries the row's id (content_hash), or the row has none and the title agrees."""
    meta = read_keys(text, "uid", "id", "content_hash", "title")
    wanted = str(row["content_hash"] or "")
    if wanted:
        return wanted in (meta.get("id"), meta.get("content_hash"), meta.get("uid"))
    return bool(meta.get("title")) and meta.get("title") == str(row["title"] or "")


def _ensure_pending(conn: sqlite3.Connection) -> None:
    conn.execute(_PENDING_DDL)


def _has_pending_table(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'note_tombstone_pending'").fetchone() is not None


def pending_count(conn: sqlite3.Connection) -> int:
    if not _has_pending_table(conn):
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM note_tombstone_pending").fetchone()[0])


def record_pending(conn: sqlite3.Connection, learning_id: str, status: str,
                   superseded_by_learning_id: Optional[str], error: str,
                   docs_dir: Optional[Path] = None) -> None:
    """Keep a retirement whose note write failed; retry_pending tries it again, in the same folder."""
    _ensure_pending(conn)
    with conn:
        conn.execute(
            "INSERT INTO note_tombstone_pending "
            "(learning_id, status, superseded_by_learning_id, docs_dir, error) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(learning_id) DO UPDATE SET "
            "status = excluded.status, superseded_by_learning_id = excluded.superseded_by_learning_id, "
            "docs_dir = excluded.docs_dir, error = excluded.error, attempts = attempts + 1",
            (learning_id, status, superseded_by_learning_id,
             str(Path(docs_dir).expanduser().resolve()) if docs_dir else "", error[:200]))


def retry_pending(conn: sqlite3.Connection, docs_dir: Optional[Path] = None) -> int:
    """Try every kept retirement again, in the folder it was made for; returns how many are now
    written (or have no note to write). Anything else stays kept."""
    if not _has_pending_table(conn):     # never create the table just to look: exports must round-trip
        return 0
    rows = conn.execute(
        "SELECT learning_id, status, superseded_by_learning_id, docs_dir FROM note_tombstone_pending").fetchall()
    done = 0
    for learning_id, status, superseded_by, stored_dir in rows:
        folder = Path(stored_dir) if stored_dir else docs_dir   # the folder the retirement was made for
        try:
            tombstone_learning(conn, learning_id, status, superseded_by, folder)
        except TombstoneWriteError as exc:
            record_pending(conn, learning_id, status, superseded_by, str(exc), folder)
            continue
        with conn:
            conn.execute("DELETE FROM note_tombstone_pending WHERE learning_id = ?", (learning_id,))
        done += 1
    return done


def tombstone_learning(
    conn: sqlite3.Connection,
    learning_id: str,
    status: str,
    superseded_by_learning_id: Optional[str] = None,
    docs_dir: Optional[Path] = None,
) -> str:
    """Tombstone the notes behind a DB learning.

    Returns "tombstoned", or "no-note" when the folder holds no note for it (nothing to write).
    Raises TombstoneWriteError for everything that left a note unwritten (folder missing, read or
    write error, the replacing note's uid not written, the notes lock busy): keep the retirement.
    The replacing note gets a uid if it has none, so `superseded_by` is always a uid.
    """
    docs_dir = docs_dir or documents_dir()
    if not docs_dir.is_dir():
        raise TombstoneWriteError(f"notes folder is missing: {docs_dir}")
    try:
        conn.row_factory = sqlite3.Row
        # Pick the notes under the lock: a copy written by whoever held it before us is included.
        with _kb_write_lock(docs_dir):
            row = conn.execute(
                "SELECT id, title, content_hash, artifact_path FROM learnings WHERE id = ?", (learning_id,)
            ).fetchone()
            notes = _notes_for_row(row, docs_dir, strict=True) if row else []
            if not notes:
                return "no-note"
            live_notes: list[Path] = []
            if superseded_by_learning_id:
                live_row = conn.execute(
                    "SELECT id, title, content_hash, artifact_path FROM learnings WHERE id = ?",
                    (superseded_by_learning_id,),
                ).fetchone()
                live_notes = [n for n in (_notes_for_row(live_row, docs_dir, strict=True) if live_row else [])
                              if n not in notes]
                live_notes.sort(key=lambda n: _is_tombstoned(n.read_bytes().decode("utf-8")))  # live copy first
            live_uid = None
            if live_notes:
                live_uid = ensure_uid(live_notes[0])
                if live_uid is None:
                    raise TombstoneWriteError(f"{live_notes[0].name}: its uid could not be written")
            # Every copy of the learning (folded duplicates share an id); a copy that is
            # already a tombstone keeps its state.
            for note in notes:
                if not _is_tombstoned(note.read_bytes().decode("utf-8")):
                    tombstone(note, status, live_uid)
        return "tombstoned"
    except TombstoneWriteError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, sqlite3.Error) as exc:
        raise TombstoneWriteError(str(exc)) from exc


def rebuild_lifecycle(conn: sqlite3.Connection, docs_dir: Optional[Path] = None) -> dict[str, int]:
    """Copy the notes' tombstones onto reflect.db rows (rows only move toward retired).

    A row whose id/content_hash a live note still carries is skipped: folded duplicates
    share the live note's id, and their tombstone must not retire the learning.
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
    row_by_uid: dict[str, sqlite3.Row] = {}
    for _, text in _notes(docs_dir):
        meta = read_keys(text, "uid", "id", "content_hash", "status", "superseded_by")
        keys = {meta.get("id", ""), meta.get("content_hash", ""), meta.get("uid", "")} - {""}
        if okf_profile.is_tombstone(meta.get("status"), meta.get("superseded_by")):
            notes.append(meta)
        else:
            live_keys |= keys
        for h in keys:
            if meta.get("uid") and h in by_hash:
                row_by_uid.setdefault(meta["uid"], by_hash[h][0])

    summary = {"tombstoned_notes": len(notes), "rows_updated": 0, "rows_unmatched": 0}
    with conn:
        for meta in notes:
            # A learning with a live copy is still live: a folded duplicate must not retire its row.
            targets = [r for h in (meta.get("id", ""), meta.get("content_hash", ""), meta.get("uid", ""))
                       if h not in live_keys for r in by_hash.get(h, [])]
            if not targets:
                summary["rows_unmatched"] += 1
                continue
            superseded = meta.get("status") == "superseded" or bool(meta.get("superseded_by"))
            status = "superseded" if superseded else "reverted"
            live = row_by_uid.get(meta.get("superseded_by", ""))
            for row in targets:
                if row["status"] in _DB_RETIRED and not row["is_latest"]:
                    continue
                conn.execute(
                    "UPDATE learnings SET status = ?, is_latest = 0, "
                    "superseded_by_learning_id = COALESCE(?, superseded_by_learning_id) WHERE id = ?",
                    (status, live["id"] if live and live["id"] != row["id"] else None, row["id"]),
                )
                summary["rows_updated"] += 1
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="note_lifecycle.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    rb = sub.add_parser("rebuild", help="copy note tombstones onto reflect.db rows")
    rb.add_argument("--db", default=None, help="reflect.db path (default: the configured one)")
    rb.add_argument("--learnings", default=None, help="KB home holding documents/ (default: ~/.learnings)")
    args = ap.parse_args(argv)

    docs = Path(args.learnings).expanduser() / "documents" if args.learnings else documents_dir()
    if args.db:
        conn = sqlite3.connect(args.db)
    else:
        import reflect_db

        conn = reflect_db.get_conn()
    summary = rebuild_lifecycle(conn, docs)
    print(" ".join(f"{k}={v}" for k, v in summary.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
