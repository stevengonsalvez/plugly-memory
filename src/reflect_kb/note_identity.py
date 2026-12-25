"""Find and write notes in documents/ by stable identity.

A note's identity is its `uid` (ULID, frontmatter), not its file name: names
of old notes never change and an edit rewrites the file it came from. Lookups
read raw text first and parse only a file that mentions the key, so scanning a
few thousand notes stays cheap.
"""

from __future__ import annotations

import os
import shutil
import tempfile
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


class NoteChanged(RuntimeError):
    """The note's bytes changed between the last read and the replace (an editor saved): not overwritten."""


def lock_path(docs_dir: Path) -> Path:
    """The lock belongs to the resolved folder, so a symlinked documents/ and its target share it."""
    return Path(docs_dir).resolve().parent / LOCK_NAME


def acquire_kb_write_lock(docs_dir: Path, wait_s: float):
    """The open, locked handle (release with release_kb_write_lock); KbBusy after `wait_s`."""
    handle = open(lock_path(docs_dir), "a+")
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
    """Every regular note in documents/ (flat, sorted). Sidecars, dot-dirs and symlinks are not notes:
    replacing a link would turn it into a plain file (see symlinked_notes)."""
    try:
        return sorted(p for p in Path(docs_dir).glob("*.md") if p.is_file() and not p.is_symlink())
    except OSError:
        return []


def symlinked_notes(docs_dir: Path) -> list[Path]:
    """The `*.md` links in documents/, which are left alone and reported."""
    try:
        return sorted(p for p in Path(docs_dir).glob("*.md") if p.is_symlink())
    except OSError:
        return []


def sync_dir(folder: Path) -> None:
    """fsync the folder so a rename or link survives a crash (best effort where a folder cannot be opened)."""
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


def find_by_uid(docs_dir: Path, uid: str) -> list[Path]:
    """Every note carrying exactly this `uid` (one, unless a note was copied: the caller refuses then).
    NoteUnreadable when a note that mentions it cannot be read with certainty."""
    return [path for path, text in iter_notes(docs_dir)
            if _keys_if_mentions(path, text, uid).get("uid") == uid]


def is_plain_note(path: Path) -> bool:
    """A regular file that is not a symlink: the only thing a note write may replace."""
    return path.is_file() and not path.is_symlink()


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


def _umask_mode() -> int:
    """The mode a plain new file gets (0o666 minus the umask)."""
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def _temp_beside(path: Path):
    """A new, randomly named, exclusively created temp file beside `path`: (open handle, name).
    Never an existing name and never through a link. mkstemp makes it private; it is chmod'ed to
    what a plain new file would get (a replace of an existing note then keeps that note's mode)."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    if hasattr(os, "fchmod"):
        os.fchmod(fd, _umask_mode())
    return os.fdopen(fd, "wb"), name


def _unlink_quietly(name: str) -> None:
    if os.path.lexists(name):
        os.unlink(name)


def create_note(path: Path, data: bytes) -> None:
    """Create a new note that appears whole or not at all; FileExistsError when the name is taken.

    The text is written and synced to a temp file beside it, then published with a hard link,
    which never replaces an existing file, and the folder is synced. A kill leaves at most a hidden
    temp file. Without hard links this fails (OSError) rather than publish a note that could be
    left half written.
    """
    fh, tmp = _temp_beside(path)
    try:
        with fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)
        sync_dir(path.parent)
    finally:
        _unlink_quietly(tmp)


def write_note(path: Path, data: bytes, *, mtime_ns: int | None = None, expect: bytes | None = None) -> None:
    """Replace a note atomically (new random temp file beside it), keeping its mode.

    `mtime_ns` is set on the temp file before the swap, so a kill never leaves the new
    text with a new mtime. `expect` is the text the new one was made from: it is compared with the file
    right before the replace, and NoteChanged is raised (nothing written) if an editor saved meanwhile.
    The folder is synced after the rename.
    """
    fh, tmp = _temp_beside(path)
    try:
        with fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        if mtime_ns is not None:
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
        if expect is not None and read_bytes(path) != expect:
            raise NoteChanged(f"{path.name} changed while it was being rewritten")
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        _unlink_quietly(tmp)


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None
