"""Import fleet-lambda JSONL artifacts as quarantined markdown learnings.

fleet-lambda records three kinds of memory on disk:

* ``patterns.jsonl``      — reusable patterns/heuristics an agent has distilled.
* ``discoveries.jsonl``   — problem/solution pairs (plus a ``discoveries-archive.jsonl``
  of retired ones). ``retracted: true`` entries are skipped.
* corrections           — a ``corrections.md`` markdown ledger and/or a
  ``pending-corrections.jsonl`` of unprocessed correction signals.

Each entry becomes one markdown document written the same way ``reflect add``
writes docs: a `uid` (ULID) in frontmatter and a `<slug>-<uid8>.md` file name. A
re-import finds the note by its `content_hash` (or the pre-uid content-addressed
name) and does not write a second file.
Every imported doc carries ``quarantine: true`` and ``authority: advisory`` so it
stays out of the claude/codex recall scope until Fleet explicitly promotes it.

Dedupe is by ``content_hash`` (full sha256 of title+body) through
:mod:`reflect_kb.fleet.ledger`: re-importing the same content increments the
occurrence count instead of erroring on the filename collision — the prior
non-TTY ``click.confirm`` footgun (silent abort) is avoided entirely; we never
prompt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from reflect_kb import note_identity, okf, outbox
from reflect_kb.cli import learnings_cli
from reflect_kb.cli.learnings_cli import (
    DOCUMENTS_DIR,
    generate_document_id,
    get_repo_path,
    parse_frontmatter,
)
from reflect_kb.fleet import ledger as ledger_mod

_CATEGORY = {
    "patterns": "fleet-pattern",
    "discoveries": "fleet-discovery",
    "corrections": "fleet-correction",
}

# tag/agent substrings that steer a doc's domain away from the coding default.
_DOMAIN_KEYWORDS = {
    "personal": "personal",
    "research": "research",
    "devops": "ops",
    "infra": "ops",
    "ops": "ops",
    "security": "security",
    "writing": "writing",
}


@dataclass
class ImportResult:
    imported: int = 0
    deduped: int = 0
    skipped: int = 0
    errors: int = 0
    new_doc_ids: list[str] = field(default_factory=list)
    skipped_details: list[str] = field(default_factory=list)
    error_details: list[str] = field(default_factory=list)

    def merge(self, other: "ImportResult") -> None:
        self.imported += other.imported
        self.deduped += other.deduped
        self.skipped += other.skipped
        self.errors += other.errors
        self.new_doc_ids.extend(other.new_doc_ids)
        self.skipped_details.extend(other.skipped_details)
        self.error_details.extend(other.error_details)


def _content_hash(title: str, body: str) -> str:
    return hashlib.sha256(
        (title + "\n" + body).encode("utf-8", errors="replace")
    ).hexdigest()


def _infer_domain(tags: Iterable[Any] | None, agent: Any = None) -> str:
    hay = " ".join(str(t) for t in (tags or [])).lower()
    hay += " " + str(agent or "").lower()
    for keyword, domain in _DOMAIN_KEYWORDS.items():
        if keyword in hay:
            return domain
    return "coding"


def _clean_str(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _first_line(text: str, limit: int = 120) -> str:
    line = text.strip().splitlines()[0].strip() if text.strip() else ""
    return line[:limit]


def _normalize_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [t.strip() for t in raw.split(",") if t.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(t).strip() for t in raw if str(t).strip()]
    return []


@dataclass
class _Doc:
    """A parsed fleet entry ready to become a markdown learning."""

    title: str
    body: str
    key_insight: str
    tags: list[str]
    category: str
    source_kind: str
    source_path: str
    domain: str
    workflow_state: str = "open"
    supersedes: Optional[str] = None

    def content_hash(self) -> str:
        return _content_hash(self.title, self.body)

    def render(self, doc_id: str, occurrences: int, uid: str) -> str:
        fm: dict[str, Any] = {
            # Stable identity: `uid` is the key; recall reads `id`/`name` for the
            # Learning id and falls back to "?" when neither is present
            # (recall.py:689). `name` is the corpus convention and equals the file
            # stem, so promotion out of quarantine keeps identity.
            "uid": uid,
            "name": doc_id,
            "title": self.title,
            "category": self.category,
            "key_insight": self.key_insight,
            "tags": self.tags,
            "source_system": "fleet",
            "source_kind": self.source_kind,
            "source_path": self.source_path,
            "content_hash": self.content_hash(),
            "authority": "advisory",
            "domain": self.domain,
            "quarantine": True,
            "workflow_state": self.workflow_state,
            "occurrences": occurrences,
        }
        if self.supersedes:
            fm["supersedes"] = self.supersedes
        fm = okf.to_okf(fm, self.body, actor=okf.writer_actor("reflect-fleet-import"),
                        now=okf.file_mtime(Path(self.source_path)))
        front = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
        return f"---\n{front}\n---\n\n{self.body.strip()}\n"


# ── per-kind parsers ─────────────────────────────────────────────────────────


def _pattern_to_doc(entry: dict, source_path: str) -> _Doc:
    title = _clean_str(
        entry.get("title") or entry.get("name") or entry.get("pattern")
    )
    description = _clean_str(
        entry.get("description") or entry.get("pattern") or entry.get("body")
    )
    if not title:
        title = _first_line(description) or "Untitled pattern"
    key_insight = _clean_str(
        entry.get("key_insight") or entry.get("insight") or entry.get("summary")
    ) or _first_line(description) or title
    tags = _normalize_tags(entry.get("tags"))

    parts = []
    if description:
        parts.append(description)
    for label in ("rationale", "example", "context"):
        val = _clean_str(entry.get(label))
        if val:
            parts.append(f"## {label.title()}\n\n{val}")
    body = "\n\n".join(parts) or title

    return _Doc(
        title=title,
        body=body,
        key_insight=key_insight,
        tags=tags,
        category=_CATEGORY["patterns"],
        source_kind="patterns",
        source_path=source_path,
        domain=_infer_domain(tags, entry.get("agent")),
        supersedes=_clean_str(entry.get("supersedes")) or None,
    )


def _discovery_to_doc(entry: dict, source_path: str, workflow_state: str) -> _Doc:
    problem = _clean_str(entry.get("problem"))
    solution = _clean_str(entry.get("solution"))
    context = _clean_str(entry.get("context"))
    title = _clean_str(entry.get("title")) or _first_line(problem) or "Untitled discovery"
    key_insight = _clean_str(entry.get("key_insight")) or _first_line(solution) or title
    tags = _normalize_tags(entry.get("tags"))

    parts = []
    if problem:
        parts.append(f"## Problem\n\n{problem}")
    if context:
        parts.append(f"## Context\n\n{context}")
    if solution:
        parts.append(f"## Solution\n\n{solution}")
    body = "\n\n".join(parts) or title

    return _Doc(
        title=title,
        body=body,
        key_insight=key_insight,
        tags=tags,
        category=_CATEGORY["discoveries"],
        source_kind="discoveries",
        source_path=source_path,
        domain=_infer_domain(tags, entry.get("agent")),
        workflow_state=workflow_state,
        supersedes=_clean_str(entry.get("supersedes")) or None,
    )


def _correction_to_doc(entry: dict, source_path: str) -> _Doc:
    title = _clean_str(
        entry.get("title") or entry.get("correction") or entry.get("problem")
    )
    body = _clean_str(
        entry.get("body") or entry.get("correction") or entry.get("solution")
    )
    if not title:
        title = _first_line(body) or "Untitled correction"
    if not body:
        body = title
    key_insight = _clean_str(entry.get("key_insight")) or _first_line(body) or title
    tags = _normalize_tags(entry.get("tags"))

    return _Doc(
        title=title,
        body=body,
        key_insight=key_insight,
        tags=tags,
        category=_CATEGORY["corrections"],
        source_kind="corrections",
        source_path=source_path,
        domain=_infer_domain(tags, entry.get("agent")),
        supersedes=_clean_str(entry.get("supersedes")) or None,
    )


def _split_corrections_markdown(text: str) -> list[dict]:
    """Best-effort split of a corrections.md ledger into per-entry dicts.

    Entries are delimited by markdown headings (``# ...``). Anything before the
    first heading is ignored; a file with no headings becomes a single entry.
    """
    lines = text.splitlines()
    entries: list[dict] = []
    current_title: Optional[str] = None
    current_body: list[str] = []

    def flush() -> None:
        if current_title is None and not any(l.strip() for l in current_body):
            return
        title = current_title or _first_line("\n".join(current_body)) or "Untitled correction"
        body = "\n".join(current_body).strip()
        entries.append({"title": title, "body": body})

    for line in lines:
        if line.lstrip().startswith("#"):
            flush()
            current_title = line.lstrip("# ").strip()
            current_body = []
        else:
            current_body.append(line)
    flush()
    return entries


# ── source readers ───────────────────────────────────────────────────────────


def _read_jsonl(path: Path, result: ImportResult) -> Iterable[tuple[int, dict]]:
    """Yield ``(line_no, obj)`` for each valid JSON object; count malformed lines."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        result.errors += 1
        result.error_details.append(f"{path}: {exc}")
        return
    for line_no, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            result.skipped += 1
            result.skipped_details.append(f"{path}:{line_no}: malformed JSON ({exc.msg})")
            continue
        if not isinstance(obj, dict):
            result.skipped += 1
            result.skipped_details.append(f"{path}:{line_no}: not a JSON object")
            continue
        yield line_no, obj


def _iter_docs(root: Path, kinds: list[str], result: ImportResult) -> Iterable[_Doc]:
    if "patterns" in kinds:
        path = root / "patterns.jsonl"
        if path.exists():
            for line_no, obj in _read_jsonl(path, result):
                try:
                    yield _pattern_to_doc(obj, str(path))
                except Exception as exc:  # noqa: BLE001 — one bad entry must not abort the run
                    result.skipped += 1
                    result.skipped_details.append(f"{path}:{line_no}: {exc}")

    if "discoveries" in kinds:
        for filename, state in (
            ("discoveries.jsonl", "open"),
            ("discoveries-archive.jsonl", "archived"),
        ):
            path = root / filename
            if not path.exists():
                continue
            for line_no, obj in _read_jsonl(path, result):
                if obj.get("retracted") is True:
                    result.skipped += 1
                    result.skipped_details.append(f"{path}:{line_no}: retracted")
                    continue
                try:
                    yield _discovery_to_doc(obj, str(path), state)
                except Exception as exc:  # noqa: BLE001
                    result.skipped += 1
                    result.skipped_details.append(f"{path}:{line_no}: {exc}")

    if "corrections" in kinds:
        md_path = root / "corrections.md"
        if md_path.exists():
            try:
                sections = _split_corrections_markdown(md_path.read_text(encoding="utf-8"))
            except OSError as exc:
                sections = []
                result.errors += 1
                result.error_details.append(f"{md_path}: {exc}")
            for obj in sections:
                try:
                    yield _correction_to_doc(obj, str(md_path))
                except Exception as exc:  # noqa: BLE001
                    result.skipped += 1
                    result.skipped_details.append(f"{md_path}: {exc}")
        jsonl_path = root / "pending-corrections.jsonl"
        if jsonl_path.exists():
            for line_no, obj in _read_jsonl(jsonl_path, result):
                try:
                    yield _correction_to_doc(obj, str(jsonl_path))
                except Exception as exc:  # noqa: BLE001
                    result.skipped += 1
                    result.skipped_details.append(f"{jsonl_path}:{line_no}: {exc}")


# ── write path ───────────────────────────────────────────────────────────────


def _next_count(content_hash: str, ledger_file: Optional[Path]) -> int:
    entry = ledger_mod.load_ledger(ledger_file).get("entries", {}).get(content_hash, {})
    return int(entry.get("count", 0)) + 1


_refusal_told = False


def _commit_to_outbox(kb: Path, note: Path) -> None:
    """Commit one written note to the sync outbox; say once per import run when that is refused."""
    global _refusal_told
    if outbox.commit_on_write(kb, note) == "refused" and not _refusal_told:
        _refusal_told = True
        print(outbox.refusal_notice(), file=sys.stderr)


def _bump_occurrences(
    dest: Path, content_hash: str, ledger_file: Optional[Path], *, must_carry_hash: bool = True,
) -> tuple[str, str]:
    """Count one more sighting of `content_hash` on the note `dest`: (status, reason).

    status is "ok", "gone" (the file is truly absent), "changed" (it is another note now, or an editor
    saved while we were building ours) or "unreadable" (reason says why). The count is read from the
    ledger and the ledger entry is recorded inside the same notes lock as the rewrite, so two importers
    can never leave the note and the ledger apart. The dedupe key (`content_hash`) is over title+body only,
    so touching a frontmatter field never changes it; the replace compares the bytes it started from.
    """
    with note_identity.kb_write_lock(dest.parent, learnings_cli.WRITE_LOCK_WAIT_S):
        raw = note_identity.read_bytes(dest)
        if raw is None:
            return ("unreadable", "the file cannot be read") if os.path.lexists(dest) else ("gone", "")
        try:
            frontmatter, body = parse_frontmatter(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "unreadable", "its frontmatter cannot be read"
        if not frontmatter:
            return "unreadable", "its frontmatter cannot be read"
        carried = frontmatter.get("content_hash")
        if must_carry_hash and str(carried or "") != content_hash:
            return "changed", ""                       # another note has this name now (one without the field too)
        frontmatter["occurrences"] = _next_count(content_hash, ledger_file)
        front = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
        try:
            note_identity.write_note(
                dest, f"---\n{front}\n---\n\n{body.strip()}\n".encode("utf-8"), expect=raw)
        except note_identity.NoteChanged:
            return "changed", ""
        except OSError as exc:
            return "unreadable", f"it cannot be written ({exc})"
        ledger_mod.record_occurrence(content_hash, dest.stem, path=ledger_file)
        return "ok", ""


_HASH_LINE = re.compile(r"(?m)^content_hash:[ \t]*['\"]?([^\s'\"#]+)")


def _hash_in(text: str | None) -> str | None:
    """The content_hash a note carries. A note whose keys cannot be read (mid-edit) still carries its
    plain `content_hash:` line; seeing it keeps a re-import from making a second note for the same text."""
    if not text or "content_hash" not in text:
        return None
    value = note_identity.identity(text).get("content_hash")
    if value:
        return value
    if text.startswith("---"):
        found = _HASH_LINE.search(text.split("\n---", 1)[0])
        return found.group(1) if found else None
    return None


class _HashIndex:
    """content_hash -> note, for notes this importer wrote, kept across the whole batch.

    Every refresh lists the folder once (`os.scandir`, one stat per note) and reads only the notes
    whose fingerprint (inode, mtime_ns, ctime_ns, size) is new or changed, so importing N notes costs
    about N reads and N*N/2 stats, never N*N/2 reads. A note's `content_hash` never changes after it is
    created, so only a new or replaced file can change an answer, and a replace (rename) gives the file a
    new inode and ctime even on a coarse clock. There is no folder-level shortcut that could miss a
    write. `_by_hash` is the reverse map, so a lookup is not a scan.
    """

    def __init__(self, docs_dir: Path) -> None:
        self.docs_dir = docs_dir
        self._seen: dict[str, tuple[int, int, int, int]] = {}   # name -> fingerprint
        self._hash_of: dict[str, str] = {}                      # name -> content_hash it carries
        self._by_hash: dict[str, set[str]] = {}                 # content_hash -> names
        self.refresh()

    @staticmethod
    def _fingerprint(st: os.stat_result) -> tuple[int, int, int, int]:
        return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)

    def _forget(self, name: str) -> None:
        old = self._hash_of.pop(name, None)
        if old is not None:
            names = self._by_hash.get(old)
            if names is not None:
                names.discard(name)
                if not names:
                    self._by_hash.pop(old, None)

    def _remember(self, name: str, content_hash: str | None) -> None:
        self._forget(name)
        if content_hash:
            self._hash_of[name] = content_hash
            self._by_hash.setdefault(content_hash, set()).add(name)

    def refresh(self) -> None:
        present: set[str] = set()
        try:
            entries = list(os.scandir(self.docs_dir))
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.endswith(".md"):      # the same selection as note_identity.note_files()
                continue
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                stamp = self._fingerprint(entry.stat(follow_symlinks=False))
            except OSError:
                continue
            present.add(entry.name)
            if self._seen.get(entry.name) == stamp:
                continue
            self._seen[entry.name] = stamp
            text = note_identity.read_text(Path(entry.path))
            self._remember(entry.name, _hash_in(text))
        for gone in set(self._seen) - present:
            self._seen.pop(gone, None)
            self._forget(gone)

    def get(self, content_hash: str) -> Path | None:
        names = self._by_hash.get(content_hash)
        return self.docs_dir / min(names) if names else None

    def add(self, content_hash: str, path: Path) -> None:
        """Our own create (call it inside the lock that made it): indexed without a re-read."""
        try:
            self._seen[path.name] = self._fingerprint(path.stat())
        except OSError:
            self._seen.pop(path.name, None)
        self._remember(path.name, content_hash)

    def drop(self, name: str) -> None:
        self._seen.pop(name, None)
        self._forget(name)


def _write_sidecar(dest: Path, content: str, frontmatter: dict) -> None:
    """Best-effort entity sidecar, mirroring the ``reflect add`` auto path."""
    try:
        from reflect_kb.cli.entity_store import auto_extract_entities, write_sidecar

        doc_entities = auto_extract_entities(content, frontmatter)
        if doc_entities.entity_count > 0:
            write_sidecar(dest, doc_entities)
    except Exception:  # noqa: BLE001 — sidecar generation is never fatal
        pass


def _import_or_bump(
    doc: _Doc, content_hash: str, legacy: Path, docs_dir: Path, index: _HashIndex, ledger_file: Optional[Path],
) -> tuple[str, str] | None:
    """None when a note already carrying this text took the sighting; else (doc_id, text) of the note made.

    The existing note is found again after every change (another note may have taken its name, or it may
    be gone); only a file that is truly absent is created again. A note that cannot be read, or that keeps
    changing, fails this document with the reason: a second note for the same text is never the answer.
    """
    uid = okf.new_uid()
    changed = 0
    for _attempt in range(10):
        indexed = index.get(content_hash)
        dest = indexed or (legacy if note_identity.is_plain_note(legacy) else None)
        if dest is not None:
            status, why = _bump_occurrences(dest, content_hash, ledger_file, must_carry_hash=indexed is not None)
            if status == "ok":
                _commit_to_outbox(docs_dir.parent, dest)
                return None
            if status == "unreadable":
                raise OSError(f"{dest.name} cannot be read ({why}); the text was not imported again; "
                              f"fix the note and run the import again")
            if status == "changed":
                changed += 1
                if changed >= 3:
                    raise OSError(f"{dest.name} changed {changed} times while it was being updated; "
                                  f"run the import again")
            index.drop(dest.name)       # re-read it (changed) or forget it (gone) before resolving again
            index.refresh()
            continue
        doc_id = okf.note_stem(doc.title, uid)
        target = docs_dir / f"{doc_id}.md"
        try:
            with note_identity.kb_write_lock(docs_dir, learnings_cli.WRITE_LOCK_WAIT_S):
                index.refresh()          # reads only what another writer added or replaced
                if index.get(content_hash) or note_identity.is_plain_note(legacy):
                    continue             # imported meanwhile: that note takes the sighting
                content = doc.render(doc_id, _next_count(content_hash, ledger_file), uid)
                note_identity.create_note(target, content.encode("utf-8"))   # exclusive: never over another file
                index.add(content_hash, target)
                ledger_mod.record_occurrence(content_hash, doc_id, path=ledger_file)   # same lock as the create
            _commit_to_outbox(docs_dir.parent, target)
            return doc_id, content
        except FileExistsError:
            uid = okf.new_uid()
    raise OSError("the notes kept changing while this text was imported; run the import again")


def ingest(
    root: str | Path,
    kinds: list[str],
    *,
    dry_run: bool = False,
    ledger_file: Optional[Path] = None,
) -> ImportResult:
    """Import every ``kinds`` artifact under ``root`` into the KB.

    ``dry_run`` parses and classifies but writes nothing (no files, no ledger,
    no metrics). Returns an :class:`ImportResult` the CLI renders as a summary.
    """
    global _refusal_told
    _refusal_told = False
    root = Path(root)
    result = ImportResult()
    docs_dir = get_repo_path() / DOCUMENTS_DIR
    if not dry_run:
        docs_dir.mkdir(parents=True, exist_ok=True)

    index = _HashIndex(docs_dir)
    for doc in _iter_docs(root, kinds, result):
        try:
            hash_ = doc.content_hash()
            # Same content is already imported when a note carries its content_hash
            # (new names are uid-based) or the pre-uid content-addressed name exists.
            legacy = docs_dir / f"{generate_document_id(doc.title, doc.body)}.md"
            dest = index.get(hash_) or (legacy if note_identity.is_plain_note(legacy) else None)

            if dry_run:
                if dest is not None:
                    result.deduped += 1
                else:
                    uid = okf.new_uid()
                    result.imported += 1
                    result.new_doc_ids.append(okf.note_stem(doc.title, uid))
                continue

            made = _import_or_bump(doc, hash_, legacy, docs_dir, index, ledger_file)
            if made is None:
                result.deduped += 1
                continue
            doc_id, content = made
            frontmatter, _ = parse_frontmatter(content)
            _write_sidecar(docs_dir / f"{doc_id}.md", content, frontmatter or {})
            result.imported += 1
            result.new_doc_ids.append(doc_id)
        except Exception as exc:  # noqa: BLE001 — never let one doc abort the batch
            result.errors += 1
            result.error_details.append(f"{doc.source_path}: {exc}")

    return result
