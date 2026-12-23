"""One-time migration of an existing KB to stable note ids.

Per note in documents/:

* give it a `uid` (ULID, back-dated to the note's own age) when it lacks one.

Nothing else changes: no note is folded, superseded, retired, renamed or deleted, and
no other line of a note is touched. Notes the owner may want to look at are only listed:
live notes with the same frontmatter `id` and the same trimmed body (exact duplicates),
the same `id` with another body, or the same normalised title (lowercase, runs of
non-alphanumerics as one space, same `scope` and `project`). Hook captures
(`lrn-mini-*`, `lrn-perm-*`) are never listed. Bodies are compared as written (no
Unicode normalisation). Notes already superseded, retired or deprecated take no part.

A run holds the KB write lock (add and retire wait on it), re-reads each note right before
writing it, compares its bytes once more right before the replace and leaves it alone if it changed,
and keeps each file's mtime. Symlinked notes are never replaced (a replace would turn the link into a
plain file): they are left alone and counted. A run killed
after any write is simply run again. The file count is the same before and after, and a
second run changes nothing.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Callable

from reflect_kb import note_identity, okf

_NOT_LIVE = frozenset({"deprecated", "archived"})
_HOOK_ID_PREFIXES = ("lrn-mini-", "lrn-perm-")


class MigrationBusy(RuntimeError):
    """Another migrate-ids run holds the lock."""


@dataclass
class _Note:
    path: Path
    text: str
    fm: dict[str, Any]
    body: str
    uid: str  # existing or newly minted
    had_uid: bool
    title: str
    mtime_ns: int
    live: bool
    readable: bool = True

    @property
    def title_key(self) -> str:
        return " ".join(re.sub(r"[^a-z0-9]+", " ", self.title.lower()).split())

    @property
    def scope_key(self) -> str:
        return f"{self.fm.get('scope') or ''}|{self.fm.get('project') or self.fm.get('project_id') or ''}"

    @property
    def note_id(self) -> str:
        return str(self.fm.get("id") or "").strip()

    @property
    def is_hook(self) -> bool:
        return self.note_id.startswith(_HOOK_ID_PREFIXES) or str(
            self.fm.get("source") or "") in ("posttooluse-minilearning", "permission-pattern")


@dataclass
class Report:
    applied: bool
    files_before: int = 0
    files_after: int = 0
    notes_without_frontmatter: int = 0
    unreadable_files: int = 0
    symlinks: int = 0
    uids_assigned: int = 0
    written: set[Path] = field(default_factory=set)
    skipped: list[str] = field(default_factory=list)
    review: list[tuple[str, list[_Note]]] = field(default_factory=list)

    @staticmethod
    def title_hash(note: _Note) -> str:
        return hashlib.sha256(note.title.encode("utf-8", "replace")).hexdigest()[:8]

    def ref(self, note: _Note) -> str:
        """uid8 once the uid is on disk; a file-name hash while it is only planned (or was not written)."""
        if note.had_uid or note.path in self.written:
            return okf.uid8(note.uid)
        return "f:" + hashlib.sha256(note.path.stem.encode("utf-8", "replace")).hexdigest()[:8]

    def _tag(self, note: _Note) -> str:
        return f"{self.ref(note)}/{self.title_hash(note)}"

    def anonymous_review_lines(self) -> list[str]:
        """One line per group: only uid8 and title hashes, nothing readable."""
        return [f"{reason}: " + ", ".join(self._tag(n) for n in notes) for reason, notes in self.review]

    def detailed_lines(self) -> list[str]:
        """Full local detail (titles, file names). Never goes into a public place."""
        out = []
        for reason, notes in self.review:
            out.append(f"REVIEW {reason} (nothing was changed)")
            out.extend(f"  {self.ref(n)}  {n.path.name}  {n.title}" for n in notes)
        return out


def _epoch(value: Any) -> float | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


def _load(path: Path, text: str) -> _Note | None:
    try:
        fm, body = okf.parse_note(text)
    except ValueError:
        return None
    if not fm:
        return None
    stamp = _epoch(fm.get("updated")) or _epoch(fm.get("created")) or _epoch(fm.get("captured_at"))
    st = path.stat()
    try:
        keys = okf.read_keys(text, *note_identity.IDENTITY_KEYS)
        readable = True
    except ValueError:
        keys, readable = {}, False       # never guess: a note's uid is permanent, so it is left as it is
    uid = keys.get("uid")
    had = okf.is_uid(uid)
    return _Note(
        path=path, text=text, fm=fm, body=body.strip(),
        uid=str(uid) if had else okf.new_uid(int((stamp or st.st_mtime) * 1000)),
        had_uid=had,
        readable=readable,
        title=str(fm.get("title") or fm.get("name") or path.stem),
        mtime_ns=st.st_mtime_ns,
        live=not note_identity.is_tombstoned(keys) and keys.get("status", "").strip().lower() not in _NOT_LIVE,
    )


def _review_groups(candidates: list[_Note]) -> list[tuple[str, list[_Note]]]:
    """What the owner may want to look at: a shared id (same or other body), or a title in one scope."""
    out: list[tuple[str, list[_Note]]] = []
    seen: set[frozenset[Path]] = set()

    def add(reason: str, members: list[_Note]) -> None:
        key = frozenset(m.path for m in members)
        if len(members) > 1 and key not in seen:
            seen.add(key)
            out.append((reason, sorted(members, key=lambda m: m.path.name)))

    by_id: dict[str, list[_Note]] = {}
    by_title: dict[tuple[str, str], list[_Note]] = {}
    for n in candidates:
        if n.note_id:
            by_id.setdefault(n.note_id, []).append(n)
        key = n.title_key
        if key and not key.startswith("untitled"):
            by_title.setdefault((n.scope_key, key), []).append(n)
    for members in by_id.values():
        same_body = len({m.body for m in members}) == 1
        add("same id, same body" if same_body else "same id, other body", members)
    for members in by_title.values():
        add("same title", members)
    return sorted(out, key=lambda r: (r[0], r[1][0].path.name))


@contextmanager
def _migration_lock(docs_dir: Path):
    """The KB write lock, taken without waiting: add and retire wait on it, a second migration refuses."""
    try:
        with note_identity.kb_write_lock(docs_dir, 0.0):
            yield
    except note_identity.KbBusy as exc:
        raise MigrationBusy("another migrate-ids run (or writer) is already running") from exc


def migrate(docs_dir: Path, *, apply: bool, before_first_write: Callable[[], None] | None = None) -> Report:
    """Scan, and with `apply` write the uids. `before_first_write` runs once, under the lock, before
    anything is changed (a dry run calls it before returning): the report file is opened there, so a
    report that cannot be made stops the run before the first change."""
    docs_dir = Path(docs_dir)
    paths = note_identity.note_files(docs_dir)
    report = Report(applied=apply, files_before=len(paths))
    report.symlinks = len(note_identity.symlinked_notes(docs_dir))

    notes: list[_Note] = []
    for path in paths:
        text = note_identity.read_text(path)
        if text is None:
            report.unreadable_files += 1
            continue
        note = _load(path, text)
        if note is None:
            report.notes_without_frontmatter += 1
            continue
        if not note.readable:
            report.skipped.append(f"{report.title_hash(note)}: its keys cannot be read safely, left as is")
            continue
        notes.append(note)

    report.review = _review_groups([n for n in notes if n.live and not n.is_hook])

    writes: list[tuple[_Note, str]] = []
    for note in notes:
        if note.had_uid:
            continue
        try:
            writes.append((note, okf.set_uid(note.text, note.uid)))
        except ValueError as exc:
            report.skipped.append(f"{report.title_hash(note)}: {exc}")

    if not apply:
        if before_first_write is not None:
            before_first_write()
        report.uids_assigned = len(writes)
        report.files_after = report.files_before
        return report

    with _migration_lock(docs_dir):
        if before_first_write is not None:
            before_first_write()
        for note, text in writes:
            # Re-read right before writing: a note edited since the scan is left alone. The bytes are
            # compared once more by write_note right before the replace (an editor saving in between).
            if note_identity.read_text(note.path) != note.text:
                report.skipped.append("a note changed during the run, it was left as is")
                continue
            try:
                note_identity.write_note(
                    note.path, text.encode("utf-8"), mtime_ns=note.mtime_ns, expect=note.text.encode("utf-8"))
            except note_identity.NoteChanged:
                report.skipped.append("a note changed during the run, it was left as is")
                continue
            report.written.add(note.path)
            report.uids_assigned += 1
    report.files_after = len(note_identity.note_files(docs_dir))
    if report.files_after != report.files_before:
        raise RuntimeError(f"note file count changed ({report.files_before} -> {report.files_after})")
    return report
