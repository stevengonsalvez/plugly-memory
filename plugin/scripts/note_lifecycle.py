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
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import okf_profile  # noqa: E402

TOMBSTONE_STATUSES = ("superseded", "retired")
# Ledger statuses that already mean "not live"; a rebuild leaves these rows alone.
_DB_RETIRED = ("superseded", "reverted", "archived", "rejected")
_KEY_LINE = re.compile(r"^([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$")


def documents_dir() -> Path:
    """Where notes live: $REFLECT_LEARNINGS_DIR (the hooks' override), else $GLOBAL_LEARNINGS_PATH/documents."""
    custom = os.environ.get("REFLECT_LEARNINGS_DIR")
    if custom:
        return Path(custom).expanduser()
    home = os.environ.get("GLOBAL_LEARNINGS_PATH")
    return (Path(home).expanduser() if home else Path.home() / ".learnings") / "documents"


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


def _notes(docs_dir: Path):
    try:
        paths = sorted(p for p in Path(docs_dir).glob("*.md") if p.is_file())
    except OSError:
        return
    for path in paths:
        try:
            yield path, path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue


def find_note_path(docs_dir: Path, keys: set[str]) -> Optional[Path]:
    """The note whose `uid`, `id` or `content_hash` is one of `keys`."""
    keys = {k for k in keys if k}
    if not keys:
        return None
    for path, text in _notes(docs_dir):
        if not any(k in text for k in keys):
            continue
        found = read_keys(text, "uid", "id", "content_hash")
        if keys & set(found.values()):
            return path
    return None


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(text.encode("utf-8"))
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


def _note_for_row(row: sqlite3.Row, docs_dir: Path) -> Optional[Path]:
    artifact = str(row["artifact_path"] or "")
    if artifact.endswith(".md") and Path(artifact).expanduser().is_file():
        return Path(artifact).expanduser()
    return find_note_path(docs_dir, {str(row["content_hash"] or "")})


def tombstone_learning(
    conn: sqlite3.Connection,
    learning_id: str,
    status: str,
    superseded_by_learning_id: Optional[str] = None,
    docs_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Tombstone the note behind a DB learning. Best effort: None when there is no note.

    The replacing note gets a uid if it has none, so `superseded_by` is always a uid.
    """
    docs_dir = docs_dir or documents_dir()
    if not docs_dir.is_dir():
        return None
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, content_hash, artifact_path FROM learnings WHERE id = ?", (learning_id,)
        ).fetchone()
        note = _note_for_row(row, docs_dir) if row else None
        if note is None:
            return None
        live_uid = None
        if superseded_by_learning_id:
            live_row = conn.execute(
                "SELECT id, content_hash, artifact_path FROM learnings WHERE id = ?",
                (superseded_by_learning_id,),
            ).fetchone()
            live_note = _note_for_row(live_row, docs_dir) if live_row else None
            live_uid = ensure_uid(live_note) if live_note and live_note != note else None
        tombstone(note, status, live_uid)
        return note
    except (OSError, UnicodeDecodeError, ValueError, sqlite3.Error):
        return None


def rebuild_lifecycle(conn: sqlite3.Connection, docs_dir: Optional[Path] = None) -> dict[str, int]:
    """Copy the notes' tombstones onto reflect.db rows (rows only move toward retired)."""
    docs_dir = docs_dir or documents_dir()
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, content_hash, status, is_latest, superseded_by_learning_id FROM learnings"
    ).fetchall()
    by_hash: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        if row["content_hash"]:
            by_hash.setdefault(row["content_hash"], []).append(row)

    notes: list[dict[str, str]] = []
    for _, text in _notes(docs_dir):
        meta = read_keys(text, "uid", "id", "content_hash", "status", "superseded_by")
        if meta.get("status") in TOMBSTONE_STATUSES or meta.get("superseded_by"):
            notes.append(meta)
    row_by_uid = {
        m["uid"]: by_hash[h][0]
        for m in notes if m.get("uid")
        for h in (m.get("id", ""), m.get("content_hash", "")) if h in by_hash
    }
    # A live note is not in `notes`, so resolve superseded_by through a second pass over all notes.
    uids = {m["superseded_by"] for m in notes if m.get("superseded_by")} - set(row_by_uid)
    if uids:
        for _, text in _notes(docs_dir):
            meta = read_keys(text, "uid", "id", "content_hash")
            if meta.get("uid") in uids:
                for h in (meta.get("id", ""), meta.get("content_hash", "")):
                    if h in by_hash:
                        row_by_uid[meta["uid"]] = by_hash[h][0]

    summary = {"tombstoned_notes": len(notes), "rows_updated": 0, "rows_unmatched": 0}
    with conn:
        for meta in notes:
            targets = [r for h in (meta.get("id", ""), meta.get("content_hash", ""))
                       for r in by_hash.get(h, [])]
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
