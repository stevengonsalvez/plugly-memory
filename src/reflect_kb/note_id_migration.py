"""One-time migration of an existing KB to stable note ids.

Per note in documents/:

* give it a `uid` (ULID, back-dated to the note's own age) when it lacks one;
* fold duplicates left by an edit (#19): notes that are the same learning keep
  the newest as the live note and become tombstones (`status: superseded`,
  `superseded_by: <live uid>`).

**Same learning** (transitive): two live notes share a frontmatter `id`, or share a
normalised title (lowercase, every run of non-alphanumerics one space) inside the
same `scope` and `project`. Hook
captures (`lrn-mini-*`, `lrn-perm-*`) never fold on title (their titles are
generic per tool; each has a unique `id`), and neither do empty or "untitled..."
titles. Notes already superseded, retired or deprecated are not live and take no
part. **Newest** is the later `updated`, else `created`, else file mtime.

No file is deleted or renamed: the file count is the same before and after, and
a second run changes nothing.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from reflect_kb import note_identity, okf

_NOT_LIVE = frozenset({"superseded", "retired", "deprecated", "archived"})
_HOOK_ID_PREFIXES = ("lrn-mini-", "lrn-perm-")


@dataclass
class _Note:
    path: Path
    text: str
    fm: dict[str, Any]
    uid: str  # existing or newly minted
    had_uid: bool
    title: str
    stamp: float
    live: bool

    @property
    def title_key(self) -> str:
        return " ".join(re.sub(r"[^a-z0-9]+", " ", self.title.lower()).split())

    @property
    def scope_key(self) -> str:
        """Notes only fold on title inside the same scope and project."""
        return f"{self.fm.get('scope') or ''}|{self.fm.get('project') or self.fm.get('project_id') or ''}"

    @property
    def foldable_by_title(self) -> bool:
        key = self.title_key
        hook = str(self.fm.get("id") or "").startswith(_HOOK_ID_PREFIXES) or str(
            self.fm.get("source") or "") in ("posttooluse-minilearning", "permission-pattern")
        return bool(key) and not key.startswith("untitled") and not hook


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
    group_sizes: dict[int, int] = field(default_factory=dict)

    @staticmethod
    def title_hash(note: _Note) -> str:
        return hashlib.sha256(note.title.encode("utf-8", "replace")).hexdigest()[:8]

    def ref(self, note: _Note) -> str:
        """uid8 once the uid is on disk; a file-name hash while it is only planned."""
        if note.had_uid or self.applied:
            return okf.uid8(note.uid)
        return "f:" + hashlib.sha256(note.path.stem.encode("utf-8", "replace")).hexdigest()[:8]

    def anonymous_lines(self) -> list[str]:
        """One line per folded group: only uid8 and title hashes, nothing readable."""
        return [
            f"{self.ref(live)}/{self.title_hash(live)} <- "
            + ", ".join(f"{self.ref(n)}/{self.title_hash(n)}" for n in dupes)
            for live, dupes in self.folded
        ]

    def detailed_lines(self) -> list[str]:
        """Full local detail (titles, file names). Never goes into a public place."""
        out = []
        for live, dupes in self.folded:
            out.append(f"LIVE  {self.ref(live)}  {live.path.name}  {live.title}")
            out.extend(f"  OLD {self.ref(n)}  {n.path.name}  {n.title}" for n in dupes)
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
    fm = note_identity.parse(text)
    if not fm:
        return None
    stamp = _epoch(fm.get("updated")) or _epoch(fm.get("created")) or _epoch(fm.get("captured_at"))
    mtime = path.stat().st_mtime
    uid = fm.get("uid")
    had = okf.is_uid(uid)
    status = str(fm.get("status") or "").strip().lower()
    superseded_by = str(fm.get("superseded_by") or "").strip().lower()
    return _Note(
        path=path, text=text, fm=fm,
        uid=str(uid) if had else okf.new_uid(int((stamp or mtime) * 1000)),
        had_uid=had,
        title=str(fm.get("title") or fm.get("name") or path.stem),
        stamp=stamp or mtime,
        live=status not in _NOT_LIVE and superseded_by in ("", "null", "none", "~", "false"),
    )


def _groups(notes: list[_Note]) -> list[list[_Note]]:
    """Connected components of live notes linked by a shared id or title key."""
    parent = list(range(len(notes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first: dict[str, int] = {}
    for i, n in enumerate(notes):
        keys = []
        if str(n.fm.get("id") or "").strip():
            keys.append("id:" + str(n.fm["id"]).strip())
        if n.foldable_by_title:
            keys.append(f"title:{n.scope_key}:{n.title_key}")
        for k in keys:
            j = first.setdefault(k, i)
            parent[find(i)] = find(j)
    comps: dict[int, list[_Note]] = {}
    for i, n in enumerate(notes):
        comps.setdefault(find(i), []).append(n)
    return [c for c in comps.values() if len(c) > 1]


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

    folds: list[tuple[_Note, list[_Note]]] = []
    for comp in _groups([n for n in notes if n.live]):
        comp.sort(key=lambda n: (n.stamp, n.path.stat().st_mtime, n.path.name))
        folds.append((comp[-1], comp[:-1]))
        report.group_sizes[len(comp)] = report.group_sizes.get(len(comp), 0) + 1
    folds.sort(key=lambda f: f[0].path.name)

    def build(skip: set[Path]) -> tuple[dict[Path, str], list[tuple[_Note, list[_Note]]], list[str]]:
        """New text per note, all computed before any write. A note that cannot be edited
        safely (or is in `skip`) is left alone, and so is any fold that needs it."""
        new_text: dict[Path, str] = {}
        failed: set[Path] = set(skip)
        problems: list[str] = []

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

        for note in notes:
            if not note.had_uid:
                text = edited(note)
                if text is not None:
                    new_text[note.path] = text
        groups: list[tuple[_Note, list[_Note]]] = []
        for live, dupes in folds:
            if live.path in failed:
                continue
            folded = []
            for dupe in dupes:
                text = edited(dupe, status="superseded", superseded_by=live.uid)
                if text is not None:
                    new_text[dupe.path] = text
                    folded.append(dupe)
            if folded:
                groups.append((live, folded))
        return new_text, groups, problems

    new_text, groups, report.skipped = build(set())
    if apply:
        # Re-read just before writing: a note edited since the scan (live KB, --i-have-a-backup)
        # is left alone, and so is any fold that needs it.
        original = {n.path: n.text for n in notes}
        changed = {p for p in new_text if note_identity.read_text(p) != original[p]}
        if changed:
            new_text, groups, report.skipped = build(changed)
            report.skipped += ["a note changed during the run, left as is"] * len(changed)

    report.folded = groups
    report.uids_assigned = sum(1 for n in notes if not n.had_uid and n.path in new_text)
    report.groups_folded = len(report.folded)
    report.notes_superseded = sum(len(d) for _, d in report.folded)

    if apply:
        for path, text in new_text.items():
            st = path.stat()
            note_identity.write_note(path, text.encode("utf-8"))
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        report.files_after = len(note_identity.note_files(docs_dir))
        if report.files_after != report.files_before:
            raise RuntimeError(
                f"note file count changed ({report.files_before} -> {report.files_after})")
    else:
        report.files_after = report.files_before
    return report
