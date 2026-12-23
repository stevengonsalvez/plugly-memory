"""Find and write notes in documents/ by stable identity.

A note's identity is its `uid` (ULID, frontmatter), not its file name: names
of old notes never change and an edit rewrites the file it came from. Lookups
read raw text first and parse only a file that mentions the key, so scanning a
few thousand notes stays cheap.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from reflect_kb import okf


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


def is_tombstoned(fm: dict[str, Any]) -> bool:
    return (str(fm.get("status") or "").strip().lower() in ("superseded", "retired")
            or str(fm.get("superseded_by") or "").strip().lower() not in ("", "null", "none", "~"))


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
        target = fm.get("superseded_by")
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


def write_note(path: Path, data: bytes) -> None:
    """Replace a note atomically (temp file beside it), keeping its mode."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
