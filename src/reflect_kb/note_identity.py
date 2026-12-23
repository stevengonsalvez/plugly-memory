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


def parse(text: str | None) -> dict[str, Any]:
    """Frontmatter of `text`; {} when absent, unreadable or unparseable."""
    if text is None:
        return {}
    try:
        return okf.parse_note(text)[0]
    except ValueError:
        return {}


def frontmatter_of(path: Path) -> dict[str, Any]:
    return parse(read_text(path))


def iter_notes(docs_dir: Path) -> Iterator[tuple[Path, str]]:
    """(path, text) for every readable note, one at a time."""
    for path in note_files(docs_dir):
        text = read_text(path)
        if text is not None:
            yield path, text


def find_same_text(docs_dir: Path, title: str, body: str) -> Path | None:
    """A note with this exact title and (trimmed) body: the same text added twice is one note.

    The live copy wins; when every match is a tombstone, follow it to the live note.
    """
    matches: list[tuple[Path, dict[str, Any]]] = []
    for path, text in iter_notes(docs_dir):
        if title and title in text:
            try:
                fm, other = okf.parse_note(text)
            except ValueError:
                continue
            if str(fm.get("title") or "") == title and other.strip() == body.strip():
                matches.append((path, fm))
    live = next((p for p, fm in matches if not is_tombstoned(fm)), None)
    if live is not None or not matches:
        return live
    for _, fm in matches:
        if (found := follow_to_live(docs_dir, fm)) is not None:
            return found
    return matches[0][0]


def is_tombstoned(fm: dict[str, Any]) -> bool:
    return okf.is_tombstone(fm.get("status"), fm.get("superseded_by"))


def find_note(docs_dir: Path, *, uid: str | None = None, note_id: str | None = None) -> Path | None:
    """The note carrying `uid`; else the note carrying frontmatter `id` == note_id.

    Several notes can share an id (folded duplicates). The live one wins; when
    every copy is a tombstone, follow `superseded_by` to the live note.
    """
    by_id: list[tuple[Path, dict[str, Any]]] = []
    for path, text in iter_notes(docs_dir):
        if uid and uid in text and parse(text).get("uid") == uid:
            return path
        if note_id and note_id in text:
            fm = parse(text)
            if str(fm.get("id") or "") == note_id:
                by_id.append((path, fm))
    live = next((p for p, fm in by_id if not is_tombstoned(fm)), None)
    if live is not None or not by_id:
        return live
    for _, fm in by_id:
        if (found := follow_to_live(docs_dir, fm)) is not None:
            return found
    return by_id[0][0]


def follow_to_live(docs_dir: Path, fm: dict[str, Any], max_hops: int = 8) -> Path | None:
    """Follow `superseded_by` from a tombstone to a live note; None at a dead end or a cycle."""
    seen: set[str] = set()
    for _ in range(max_hops):
        target = str(fm.get("superseded_by") or "")
        if not okf.is_uid(target) or target in seen:
            return None
        seen.add(target)
        found = find_note(docs_dir, uid=target)
        if found is None:
            return None
        fm = frontmatter_of(found)
        if not is_tombstoned(fm):
            return found
    return None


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
