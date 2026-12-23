"""One-time migration of an existing KB to stable note ids.

Per note in documents/:

* give it a `uid` (ULID, back-dated to the note's own age) when it lacks one;
* fold exact duplicates left by an edit (#19): live notes with the **same
  frontmatter `id` and the same body after trimming** keep the newest as the live
  note and the rest become tombstones (`status: superseded`, `superseded_by: <live uid>`).

Nothing else changes. Notes that share an `id` but differ in body, or share a
normalised title (lowercase, runs of non-alphanumerics as one space, same `scope`
and `project`), are only listed for the owner to decide. Hook captures
(`lrn-mini-*`, `lrn-perm-*`) never fold and are never listed. Bodies are compared
as written (no Unicode normalisation). Notes already superseded, retired or
deprecated take no part. **Newest** is the later `updated`, else `created`, else
file mtime.

A run holds one lock, re-reads every member of a group right before writing it and
skips the group if any changed, writes the winner before the losers that point at it,
and keeps each file's mtime. A run killed after any write is simply run again.
No file is deleted or renamed: the file count is the same before and after, and a
second run changes nothing.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from reflect_kb import _filelock, note_identity, okf

_NOT_LIVE = frozenset({"deprecated", "archived"})
_HOOK_ID_PREFIXES = ("lrn-mini-", "lrn-perm-")
LOCK_NAME = ".migrate-ids.lock"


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
    stamp: float
    mtime_ns: int
    live: bool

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
    uids_assigned: int = 0
    groups_folded: int = 0
    notes_superseded: int = 0
    skipped: list[str] = field(default_factory=list)
    folded: list[tuple[_Note, list[_Note]]] = field(default_factory=list)
    review: list[tuple[str, list[_Note]]] = field(default_factory=list)
    group_sizes: dict[int, int] = field(default_factory=dict)

    @staticmethod
    def title_hash(note: _Note) -> str:
        return hashlib.sha256(note.title.encode("utf-8", "replace")).hexdigest()[:8]

    def ref(self, note: _Note) -> str:
        """uid8 once the uid is on disk; a file-name hash while it is only planned."""
        if note.had_uid or self.applied:
            return okf.uid8(note.uid)
        return "f:" + hashlib.sha256(note.path.stem.encode("utf-8", "replace")).hexdigest()[:8]

    def _tag(self, note: _Note) -> str:
        return f"{self.ref(note)}/{self.title_hash(note)}"

    def anonymous_lines(self) -> list[str]:
        """One line per folded group: only uid8 and title hashes, nothing readable."""
        return [f"{self._tag(live)} <- " + ", ".join(self._tag(n) for n in dupes)
                for live, dupes in self.folded]

    def anonymous_review_lines(self) -> list[str]:
        return [f"{reason}: " + ", ".join(self._tag(n) for n in notes) for reason, notes in self.review]

    def detailed_lines(self) -> list[str]:
        """Full local detail (titles, file names). Never goes into a public place."""
        out = []
        for live, dupes in self.folded:
            out.append(f"LIVE  {self.ref(live)}  {live.path.name}  {live.title}")
            out.extend(f"  OLD {self.ref(n)}  {n.path.name}  {n.title}" for n in dupes)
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
    uid = fm.get("uid")
    had = okf.is_uid(uid)
    return _Note(
        path=path, text=text, fm=fm, body=body.strip(),
        uid=str(uid) if had else okf.new_uid(int((stamp or st.st_mtime) * 1000)),
        had_uid=had,
        title=str(fm.get("title") or fm.get("name") or path.stem),
        stamp=stamp or st.st_mtime,
        mtime_ns=st.st_mtime_ns,
        live=not okf.is_tombstone(fm.get("status"), fm.get("superseded_by"))
        and str(fm.get("status") or "").strip().lower() not in _NOT_LIVE,
    )


def _exact_groups(notes: list[_Note]) -> list[list[_Note]]:
    """Live non-hook notes with the same id and the same trimmed body."""
    groups: dict[tuple[str, str], list[_Note]] = {}
    for n in notes:
        if n.note_id:
            groups.setdefault((n.note_id, n.body), []).append(n)
    return [g for g in groups.values() if len(g) > 1]


def _review_groups(reps: list[_Note]) -> list[tuple[str, list[_Note]]]:
    """What the owner has to decide: distinct notes sharing an id, or a title in one scope."""
    out: list[tuple[str, list[_Note]]] = []
    seen: set[frozenset[Path]] = set()

    def add(reason: str, members: list[_Note]) -> None:
        key = frozenset(m.path for m in members)
        if len(members) > 1 and key not in seen:
            seen.add(key)
            out.append((reason, sorted(members, key=lambda m: m.path.name)))

    by_id: dict[str, list[_Note]] = {}
    by_title: dict[tuple[str, str], list[_Note]] = {}
    for n in reps:
        if n.note_id:
            by_id.setdefault(n.note_id, []).append(n)
        key = n.title_key
        if key and not key.startswith("untitled"):
            by_title.setdefault((n.scope_key, key), []).append(n)
    for members in by_id.values():
        add("same id, other body", members)
    for members in by_title.values():
        add("same title", members)
    return sorted(out, key=lambda r: r[1][0].path.name)


@contextmanager
def _migration_lock(docs_dir: Path):
    """One migration at a time per KB: the lock file sits beside documents/, not in it."""
    with open(docs_dir.parent / LOCK_NAME, "a+") as handle:
        try:
            _filelock.lock(handle, blocking=False)
        except (BlockingIOError, OSError) as exc:
            raise MigrationBusy("another migrate-ids run is already running") from exc
        try:
            yield
        finally:
            _filelock.unlock(handle)


@dataclass
class _Unit:
    """Notes to re-check, then the writes to make, in order (winner before losers)."""

    check: list[_Note]
    writes: list[tuple[_Note, str]]
    group: tuple[_Note, list[_Note]] | None = None


def migrate(docs_dir: Path, *, apply: bool) -> Report:
    docs_dir = Path(docs_dir)
    paths = note_identity.note_files(docs_dir)
    report = Report(applied=apply, files_before=len(paths))

    notes: list[_Note] = []
    for path in paths:
        text = note_identity.read_text(path)
        note = _load(path, text) if text is not None else None
        if note is None:
            report.notes_without_frontmatter += 1
            continue
        notes.append(note)

    candidates = [n for n in notes if n.live and not n.is_hook]
    folds: list[tuple[_Note, list[_Note]]] = []
    folded_paths: set[Path] = set()
    for comp in _exact_groups(candidates):
        comp.sort(key=lambda n: (n.stamp, n.mtime_ns, n.path.name))
        folds.append((comp[-1], comp[:-1]))
        folded_paths.update(n.path for n in comp[:-1])
        report.group_sizes[len(comp)] = report.group_sizes.get(len(comp), 0) + 1
    folds.sort(key=lambda f: f[0].path.name)
    report.review = _review_groups([n for n in candidates if n.path not in folded_paths])

    problems: list[str] = []
    failed: set[Path] = set()

    def edited(note: _Note, **tombstone: Any) -> str | None:
        if note.path in failed:
            return None
        try:
            text = note.text if note.had_uid else okf.set_uid(note.text, note.uid)
            return okf.tombstone_note(text, **tombstone) if tombstone else text
        except ValueError as exc:
            problems.append(f"{report.title_hash(note)}: {exc}")
            failed.add(note.path)
            return None

    units: list[_Unit] = []
    in_group: set[Path] = set()
    for live, dupes in folds:
        winner = edited(live)
        if winner is None:
            continue
        writes: list[tuple[_Note, str]] = [] if live.had_uid else [(live, winner)]
        folded: list[_Note] = []
        for dupe in dupes:
            text = edited(dupe, status="superseded", superseded_by=live.uid)
            if text is not None:
                writes.append((dupe, text))
                folded.append(dupe)
        if folded:
            units.append(_Unit([live, *folded], writes, (live, folded)))
            in_group.update(n.path for n in [live, *folded])
    for note in notes:
        if not note.had_uid and note.path not in in_group:
            text = edited(note)
            if text is not None:
                units.append(_Unit([note], [(note, text)]))
    report.skipped = problems

    def tally(done: list[_Unit]) -> None:
        report.folded = [u.group for u in done if u.group]
        report.groups_folded = len(report.folded)
        report.notes_superseded = sum(len(d) for _, d in report.folded)
        report.uids_assigned = sum(1 for u in done for n, _ in u.writes if not n.had_uid)

    if not apply:
        tally(units)
        report.files_after = report.files_before
        return report

    done: list[_Unit] = []
    with _migration_lock(docs_dir):
        for unit in units:
            # Re-read every member right before writing: a note edited since the scan is left alone,
            # and so is the whole group it belongs to.
            if any(note_identity.read_text(n.path) != n.text for n in unit.check):
                report.skipped.append("a note changed during the run, its group was left as is")
                continue
            for note, text in unit.writes:
                note_identity.write_note(note.path, text.encode("utf-8"), mtime_ns=note.mtime_ns)
            done.append(unit)
    tally(done)
    report.files_after = len(note_identity.note_files(docs_dir))
    if report.files_after != report.files_before:
        raise RuntimeError(f"note file count changed ({report.files_before} -> {report.files_after})")
    return report
