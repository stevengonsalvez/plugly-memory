"""Find and write notes in documents/ by stable identity.

A note's identity is its `uid` (ULID, frontmatter), not its file name: names
of old notes never change and an edit rewrites the file it came from. Lookups
read raw text first and parse only a file that mentions the key, so scanning a
few thousand notes stays cheap.
"""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from reflect_kb import _filelock, okf

# One lock for every writer of a KB's notes (add, migrate-ids, retire). It sits beside
# documents/, not in it. plugin/scripts/note_lifecycle.py uses the same name.
LOCK_NAME = ".notes-write.lock"


class KbBusy(RuntimeError):
    """Another writer holds the KB write lock."""


def acquire_kb_write_lock(docs_dir: Path, wait_s: float):
    """The open, locked handle (release with release_kb_write_lock); KbBusy after `wait_s`."""
    handle = open(Path(docs_dir).parent / LOCK_NAME, "a+")
    deadline = time.monotonic() + wait_s
    while True:
        try:
            _filelock.lock(handle, blocking=False)
            return handle
        except (BlockingIOError, OSError) as exc:
            if time.monotonic() >= deadline:
                handle.close()
                raise KbBusy("another writer holds the notes lock (a migration or edit is running)") from exc
            time.sleep(0.05)


def release_kb_write_lock(handle) -> None:
    try:
        _filelock.unlock(handle)
    finally:
        handle.close()


@contextmanager
def kb_write_lock(docs_dir: Path, wait_s: float = 0.0):
    handle = acquire_kb_write_lock(docs_dir, wait_s)
    try:
        yield
    finally:
        release_kb_write_lock(handle)


def note_files(docs_dir: Path) -> list[Path]:
    """Every note in documents/ (flat, sorted). Sidecars and dot-dirs are not notes."""
    try:
        return sorted(p for p in Path(docs_dir).glob("*.md") if p.is_file())
    except OSError:
        return []


def read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


IDENTITY_KEYS = ("uid", "id", "content_hash", "status", "superseded_by")


def identity(text: str | None) -> dict[str, str]:
    """The identity and lifecycle keys of a note, read by the one frontmatter reader
    (okf.read_keys, the same code the plugin uses); {} when the note cannot be read with certainty."""
    if text is None:
        return {}
    try:
        return okf.read_keys(text, *IDENTITY_KEYS)
    except ValueError:
        return {}


class NoteUnreadable(ValueError):
    """A note that mentions the key looked for, but whose keys cannot be read with certainty."""


def _keys_if_mentions(path: Path, text: str, needle: str) -> dict[str, str]:
    if needle not in text:
        return {}
    keys = identity(text)
    if not keys and not _readable(text):
        raise NoteUnreadable(f"{path.name} mentions {needle[:12]}... but its keys cannot be read safely")
    return keys


def _readable(text: str) -> bool:
    try:
        okf.read_keys(text, *IDENTITY_KEYS)
    except ValueError:
        return False
    return True


def identity_of(path: Path) -> dict[str, str]:
    """Like identity() for a file; ValueError when the file or its keys cannot be read."""
    text = read_text(path)
    if text is None:
        raise ValueError(f"{path.name} cannot be read")
    return okf.read_keys(text, *IDENTITY_KEYS)


def iter_notes(docs_dir: Path) -> Iterator[tuple[Path, str]]:
    """(path, text) for every readable note, one at a time."""
    for path in note_files(docs_dir):
        text = read_text(path)
        if text is not None:
            yield path, text


def is_tombstoned(keys: dict[str, str]) -> bool:
    return okf.is_tombstone(keys.get("status"), keys.get("superseded_by"))


def find_by_uid(docs_dir: Path, uid: str) -> Path | None:
    """The note carrying exactly this `uid`; None when there is none. NoteUnreadable when a note that
    mentions it cannot be read with certainty."""
    for path, text in iter_notes(docs_dir):
        if _keys_if_mentions(path, text, uid).get("uid") == uid:
            return path
    return None


def find_by_id(docs_dir: Path, note_id: str) -> list[Path]:
    """Every note whose frontmatter `id` is `note_id`, live or not. Never follows `superseded_by`."""
    found = []
    for path, text in iter_notes(docs_dir):
        if _keys_if_mentions(path, text, note_id).get("id") == note_id:
            found.append(path)
    return found


def find_same_text(docs_dir: Path, title: str, body: str) -> list[Path]:
    """Every note with this exact title and (trimmed) body."""
    found = []
    for path, text in iter_notes(docs_dir):
        if title and title in text:
            try:
                fm, other = okf.parse_note(text)
            except ValueError:
                continue
            if str(fm.get("title") or "") == title and other.strip() == body.strip():
                found.append(path)
    return found


def create_note(path: Path, data: bytes) -> None:
    """Create a new note; FileExistsError when the name is taken (never overwrites)."""
    with open(path, "xb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def write_note(path: Path, data: bytes, *, mtime_ns: int | None = None) -> None:
    """Replace a note atomically (temp file beside it), keeping its mode.

    `mtime_ns` is set on the temp file before the swap, so a kill never leaves the new
    text with a new mtime.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        if mtime_ns is not None:
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
