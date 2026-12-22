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


def find_note(docs_dir: Path, *, uid: str | None = None, note_id: str | None = None) -> Path | None:
    """The note carrying `uid`; else the first carrying frontmatter `id` == note_id."""
    by_id: Path | None = None
    for path, text in iter_notes(docs_dir):
        if uid and uid in text and parse(text).get("uid") == uid:
            return path
        if note_id and by_id is None and note_id in text and str(parse(text).get("id") or "") == note_id:
            by_id = path
    return by_id


def write_note(path: Path, data: bytes) -> None:
    """Replace a note atomically (temp file beside it), keeping its mode."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
