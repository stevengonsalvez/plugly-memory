"""Merging two outbox histories (slice 3b): the repo-level half of the merge driver.

merge_ref(repo, ref, policy=...) merges another machine's branch into the one checked out, with the
frontmatter-aware driver of sync_merge. The caller holds the outbox lock.

What it guarantees:
- All or nothing. Anything that goes wrong after the merge starts (a driver failure, a git error, a
  timeout, an exception of ours) aborts the merge and restores the exact state before it, spool
  included. A merge left in progress by a crashed run is aborted when the next one starts.
- Delete against edit keeps the edit and writes a conflicts/<uid>.yaml entry.
- The merged tree is gated here, not trusted: only notes and sidecars under documents/ and conflict
  records are taken, each must pass THIS machine's policy and secret scan, and .gitignore is never
  taken. A path that fails is dropped (this machine's copy stays) and counted, never named.
- No conflict marker is ever written by us: the driver exits non-zero if its result holds more marker
  lines than either input, and git then aborts the merge. A note that merely quotes such lines is data.

Local only: this module runs no fetch and no push, and talks to no remote.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from reflect_kb import outbound, outbox_trust, sync_merge
from reflect_kb.outbox import OutboxError, git, sync_dir

DRIVER_MODULE = "reflect_kb.sync_merge"
_CONFLICTS_DIR = "conflicts"
_DRIVERS = (("reflect-note", "note"), ("reflect-sidecar", "sidecar"), ("reflect-conflicts", "conflicts"))
_REGULAR = ("100644", "100755")


@dataclass
class MergeResult:
    ok: bool
    reason: str | None = None             # "unresolved", "git" or "error" when not ok
    conflicts: int = 0                    # same-key and body clashes the driver resolved
    false_conflicts: int = 0              # edits plain git would have stopped on, merged cleanly
    kept_edit: int = 0                    # notes one machine removed and the other edited: the edit stays
    dropped: int = 0                      # paths this machine's gate would not take
    dropped_by_reason: dict[str, int] = field(default_factory=dict)
    dropped_paths: dict[str, str] = field(default_factory=dict)       # path -> reason class (never shown to a user)
    old_head: str = ""
    new_head: str = ""


# ---------------------------------------------------------------------------
# Driver configuration
# ---------------------------------------------------------------------------


def _driver(mode: str) -> str:
    return f"{shlex.quote(sys.executable)} -m {DRIVER_MODULE} {mode} %O %A %B %P"


def _any_case(text: str) -> str:
    return "".join(f"[{c.upper()}{c.lower()}]" if c.isalpha() else c for c in text)


def _attributes() -> str:
    md, side = "*[.][mM][dD]", f"*{_any_case('.entities.yaml')}"
    return (
        f"documents/{md} merge=reflect-note\n"
        f"documents/**/{md} merge=reflect-note\n"
        f"documents/{side} merge=reflect-sidecar\n"
        f"documents/**/{side} merge=reflect-sidecar\n"
        f"{_CONFLICTS_DIR}/*.yaml merge=reflect-conflicts\n"
        "hosts/*.yaml merge=reflect-sidecar\n"          # one side; merge_ref then decides whether to take it
        ".gitignore merge=reflect-sidecar\n"          # one side, and merge_ref then keeps this machine's anyway
    )


def _git_path(repo: Path, rel: str) -> Path:
    out = git(repo, "rev-parse", "--git-path", rel).stdout.strip()
    return Path(repo) / out


def driver_current(repo: Path) -> bool:
    """Is the driver installed, with the interpreter and command that would run now?"""
    for name, mode in _DRIVERS:
        got = git(repo, "config", "--get", f"merge.{name}.driver", check=False).stdout.strip()
        if got != _driver(mode):
            return False
    attributes = _git_path(repo, "info/attributes")
    return attributes.is_file() and attributes.read_text(encoding="utf-8") == _attributes()


def configure_driver(repo: Path) -> None:
    """Point git at the driver (repo-local config) and say which files it merges (info/attributes)."""
    for name, mode in _DRIVERS:
        git(repo, "config", f"merge.{name}.name", f"reflect {mode} merge")
        git(repo, "config", f"merge.{name}.driver", _driver(mode))
    attributes = _git_path(repo, "info/attributes")
    attributes.parent.mkdir(parents=True, exist_ok=True)
    attributes.write_text(_attributes(), encoding="utf-8")


def ensure_driver(repo: Path) -> None:
    """Reinstall the driver when it is missing or points at another interpreter (every sync command)."""
    if not driver_current(repo):
        configure_driver(repo)


# ---------------------------------------------------------------------------
# The merge
# ---------------------------------------------------------------------------


def _spool_dir(repo: Path) -> Path:
    return _git_path(repo, sync_merge.SPOOL_DIR)


def _clear_spool(repo: Path) -> None:
    folder = _spool_dir(repo)
    if folder.is_dir():
        for entry in folder.iterdir():
            entry.unlink()


def _head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def _merging(repo: Path) -> bool:
    return git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0


def stuck(repo: Path | None = None) -> bool:
    """Did a merge fail and then fail to clean up? Until it is cleaned up no merge runs (sync status shows it)."""
    return (sync_dir() / "merge-stuck").exists()


def _set_stuck(on: bool) -> None:
    flag = sync_dir() / "merge-stuck"
    if on:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("cleanup failed\n", encoding="utf-8")
    else:
        flag.unlink(missing_ok=True)


def _untracked_records(repo: Path) -> list[str]:
    """Files under conflicts/ that git does not track: what a failed merge wrote before it could stage them."""
    out = git(repo, "ls-files", "-o", "--exclude-standard", "-z", "--", _CONFLICTS_DIR).stdout
    return [p for p in out.split("\0") if p]


def _is_clean(repo: Path, old: str) -> bool:
    """Is the repo exactly as it was before the merge: no MERGE_HEAD, HEAD at old, no unmerged path, and
    the index and the work tree equal to HEAD?"""
    try:
        return (not _merging(repo) and _head(repo) == old and not _unmerged(repo)
                and git(repo, "diff", "--quiet", "HEAD", check=False).returncode == 0
                and not _untracked_records(repo))
    except OutboxError:
        return False


def _restore(repo: Path, old: str) -> bool:
    """Put the index, the work tree, HEAD and the spool exactly as they were before the merge. A cleanup
    git refused (a stale lock) or could not run (a timeout) is not hidden: the outbox is marked stuck
    BEFORE the cleanup starts and the mark is cleared only after it is verified, so it returns False and
    keeps the spool and the mark however the cleanup fails."""
    _set_stuck(True)
    try:
        if _merging(repo):
            git(repo, "merge", "--abort", check=False)
        git(repo, "reset", "-q", "--hard", old, check=False)
        for rel in _untracked_records(repo):                   # a record written but never staged is part of the failed merge
            with contextlib.suppress(OSError):
                (Path(repo) / rel).unlink()
        if not _is_clean(repo, old):
            return False
    except OutboxError:
        return False
    _clear_spool(repo)
    _set_stuck(False)
    return True


def _unmerged(repo: Path) -> dict[str, set[str]]:
    """Path -> the index stages present (1 base, 2 ours, 3 theirs) for every unmerged path."""
    out = git(repo, "ls-files", "-u", "-z").stdout.split("\0")
    stages: dict[str, set[str]] = {}
    for entry in filter(None, out):
        meta, _, path = entry.partition("\t")
        stages.setdefault(path, set()).add(meta.split()[2])
    return stages


def _safe_name(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", uid)[:80] or "note"


def sync_merge_write(path: Path, text: str) -> None:
    """Write a record through a fresh file, so an existing name (a plain file) is replaced, never followed."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _collect(repo: Path, extra: list[dict[str, Any]]) -> tuple[int, int, dict[str, set[str]], set[str]]:
    """Write the driver's spooled conflicts (and the delete-against-edit ones) to conflicts/<uid>.yaml and
    stage them: (conflicts, false conflicts, the note paths each record was written for, the records that
    could not be written because the earlier one cannot be read back)."""
    by_uid: dict[str, list[dict]] = {}
    false = conflicts = 0
    folder = _spool_dir(repo)
    items = [json.loads(e.read_text(encoding="utf-8")) | {"_name": e.name} for e in
             (sorted(folder.iterdir()) if folder.is_dir() else [])] + extra
    for data in items:
        if str(data.get("_name", "")).startswith("false-"):
            false += 1
        else:
            conflicts += 1
            by_uid.setdefault(data["uid"], []).append({**data["entry"], "path": data["path"]})
    folder_path = Path(repo) / _CONFLICTS_DIR
    notes_of: dict[str, set[str]] = {}
    blocked: set[str] = set()
    for uid, entries in by_uid.items():
        rel = f"{_CONFLICTS_DIR}/{_safe_name(uid)}.yaml"
        notes_of[rel] = {str(e["path"]) for e in entries if e.get("path")}
        target = Path(repo) / rel
        # the other machine's tree is not trusted: never read or write through a link, and never into a non-folder
        if folder_path.is_symlink() or (folder_path.exists() and not folder_path.is_dir()) or target.is_symlink():
            raise OutboxError("a conflict record path is a link")
        existing = ""
        if target.exists():
            existing, _why = outbound.read_capped(target)
            if existing is None:
                blocked.add(rel)                               # not "empty": it cannot be extended, so it is not touched
                continue
        new = sync_merge.render_conflicts(uid, entries)
        folder_path.mkdir(parents=True, exist_ok=True)
        sync_merge_write(target, sync_merge.merge_conflicts(None, existing, new))
        git(repo, "add", "--", rel)
    return conflicts, false, notes_of, blocked


def _keep_the_edit(repo: Path, stages: set[str], path: str) -> dict[str, Any] | None:
    """One side removed a note the other edited: keep the edit. The record entry (None for a sidecar)."""
    git(repo, "checkout", "--ours" if "2" in stages else "--theirs", "--", path)
    git(repo, "add", "--", path)
    if outbound.classify(path) != "note":
        return None
    text, _ = outbound.read_capped(Path(repo) / path)         # bounded, never through a link
    return {"uid": sync_merge._uid_of(text or "", path), "path": path, "entry": {"kind": "deleted"}}


def _drop(repo: Path, old: str, path: str, in_old: bool, *, changed: set[str]) -> bool:
    """Do not take this path: this machine's copy stays, and a path it never had is removed again.

    Only a path this merge itself changed may be dropped: for any other path the "never had it" branch
    would delete a note the merge did not touch. Returns whether it acted."""
    if path not in changed:
        return False
    if in_old:
        git(repo, "checkout", old, "--", path)
    else:
        git(repo, "rm", "-q", "-f", "--", path)
    return True


def _is_record(path: str) -> bool:
    parts = Path(path).parts
    return len(parts) == 2 and parts[0] == _CONFLICTS_DIR and path.endswith(".yaml")


def _record_entries(text: str) -> tuple[str, list[dict[str, Any]]]:
    """(uid, entries) of a conflict record; ("", []) when it is not one."""
    import yaml

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return "", []
    if not isinstance(data, dict):
        return "", []
    return str(data.get("uid", "")), [e for e in data.get("entries") or [] if isinstance(e, dict)]


def _record_notes(text: str) -> list[str]:
    """The note paths a conflict record speaks about."""
    return [str(e["path"]) for e in _record_entries(text)[1] if e.get("path")]


def _record_reason(text: str, policy: Any, scan: Any) -> str | None:
    """Why a conflict record may not be taken: it is held to the same rules as the notes it quotes."""
    scalars: list[str] = []
    if shape := outbound._yaml_shape_reason(text, scalars):
        return shape
    if outbound._names_excluded(scalars, policy.exclude_projects):
        return "excluded_project"
    hits = outbound.secret_reasons([text], scan, allow_without_scanner=policy.allow_without_gitleaks)
    return hits[0] if hits else None


def _unsafe_name(path: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in path)


def _old_text(repo: Path, old: str, path: str) -> str:
    """The text of a path this machine already has in HEAD. Only called for such paths, so a failure here
    is an error (the merge is aborted), never "there was no earlier record"."""
    done = git(repo, "cat-file", "blob", f"{old}:{path}", check=False)
    if done.returncode != 0:
        raise OutboxError("the earlier version of a record cannot be read")
    return done.stdout


def _gate_merged_tree(
    repo: Path, old: str, policy: Any, scan: Any,
    record_notes: dict[str, set[str]] | None = None, blocked: set[str] | None = None, ref: str | None = None,
) -> tuple[Counter[str], dict[str, str]]:
    """Judge every path the merge changed against this machine's policy; drop what it would not take.

    The other machine's tree is data until it has been judged: nothing here follows a link, reads more than
    the gate's size cap, or acts on a path the merge did not change. A conflict record follows its note
    (no note, no record), records only ever grow (a removal is never taken, a replacement is merged with the
    old record), and a record that cannot be kept takes its changed notes with it, so a losing edit is
    never silently lost. A path that a commit of ref's history wrote with a key this machine does not trust is
    not taken, whatever it holds, a removal included."""
    raw = git(repo, "diff", "--cached", "--raw", "-z", "--no-renames", old).stdout.split("\0")
    changes: list[tuple[str, str, str]] = []                  # (status, mode after, path)
    it = iter(filter(None, raw))
    for meta in it:
        path = next(it, "")
        fields = meta.lstrip(":").split()
        changes.append((fields[4][:1], fields[1], path))
    paths = [p for _, _, p in changes]
    untrusted = outbox_trust.untrusted_paths(repo, ref, set(paths)) if ref is not None else {}
    in_old = set(git(repo, "ls-tree", "-r", "-z", "--name-only", old, "--", *paths).stdout.split("\0")) - {""} if paths else set()
    dropped: Counter[str] = Counter()
    gone: set[str] = set()
    reasons: dict[str, str] = {}
    changed_paths = set(paths)

    def drop(path: str, reason: str) -> None:
        if path not in gone and _drop(repo, old, path, path in in_old, changed=changed_paths):
            gone.add(path)
            dropped[reason] += 1
            reasons[path] = reason

    def sidecars_of_dropped_notes() -> None:
        for _, _, path in changes:
            if path not in gone and outbound.classify(path) == "sidecar":
                if path[: -len(outbound.SIDECAR_SUFFIX)] + ".md" in gone:
                    drop(path, "note_dropped")

    spooled = record_notes or {}

    def drop_record(path: str, reason: str, notes: list[str] | None = None) -> None:
        """Drop a record of this merge, whatever the reason, and put back the changed notes it was written
        for: the paths come from what the driver spooled, not from reading the record back."""
        drop(path, reason)
        for n in set(notes or ()) | spooled.get(path, set()):
            if n in changed_notes_set():
                drop(n, "record_dropped")                      # the losing edit must not vanish: keep this machine's note

    def changed_notes_set() -> set[str]:
        return {p for _, _, p in changes if outbound.classify(p) == "note"}

    in_index = set(git(repo, "ls-files", "-z").stdout.split("\0")) - {""}
    records = []
    for status, mode, path in changes:
        if (outbound.classify(path) == "sidecar" and status != "D" and not _unsafe_name(path)
                and path[: -len(outbound.SIDECAR_SUFFIX)] + ".md" not in in_index):
            git(repo, "rm", "-q", "-f", "--", path)            # a sidecar whose note is gone goes with it, never kept or put back
            gone.add(path)
            continue
        if _unsafe_name(path):
            drop(path, "path")                                 # a control character can make two names look alike
        elif outbox_trust.is_host_path(path):
            if reason := outbox_trust.host_reason(repo, status, mode, path, path in in_old, path in untrusted):
                drop(path, reason)
        elif path in untrusted and _is_record(path):
            drop_record(path, outbox_trust.UNTRUSTED)
        elif path in untrusted:
            drop(path, outbox_trust.UNTRUSTED)
        elif _is_record(path):
            records.append((status, mode, path))
        elif reason := _why_not(repo, status, mode, path, policy, scan):
            drop(path, reason)
    sidecars_of_dropped_notes()
    for rel in sorted(blocked or ()):                         # a record that could not be extended: its notes go back
        for n in spooled.get(rel, set()):
            if n in changed_notes_set():
                drop(n, "record_dropped")
    kept: list[tuple[str, str, str | None, list[str]]] = []
    for status, mode, path in records:                        # first decide which records may be taken at all
        if path in gone:
            continue
        before = _old_text(repo, old, path) if path in in_old else None
        if status == "D":
            if before is not None:
                drop(path, "record_removed")                   # records only grow: this machine's stays
            continue
        if mode not in _REGULAR:
            drop_record(path, "not_a_regular_file")
            continue
        text, why = outbound.read_capped(Path(repo) / path)
        if text is None:
            drop_record(path, why or "unreadable")
            continue
        if before is not None:
            union = sync_merge.merge_conflicts(None, before, text)
            if union != text:                                  # a replaced record keeps every old entry
                sync_merge_write(Path(repo) / path, union)
                git(repo, "add", "--", path)
                text = union
        # a record is data from another machine: only paths that are notes of this repo mean anything
        notes = [n for n in _record_notes(text) if outbound.classify(n) == "note" and not _unsafe_name(n)]
        if reason := _record_reason(text, policy, scan):
            drop_record(path, reason, notes)                   # only a note this merge changed can be put back
        else:
            kept.append((path, text, before, notes))
    sidecars_of_dropped_notes()
    for path, text, before, _notes in kept:                    # then, with every note decided
        if path in gone:
            continue
        uid, entries = _record_entries(text)
        known = {sync_merge._canon(e) for e in _record_entries(before)[1]} if before else set()
        final = [e for e in entries if sync_merge._canon(e) in known or str(e.get("path", "")) not in gone]
        if len(final) != len(entries):                         # an entry of a refused note does not stay
            text = sync_merge.render_conflicts(uid, final)
            sync_merge_write(Path(repo) / path, text)
            git(repo, "add", "--", path)
        survivors = [str(e["path"]) for e in final if e.get("path")]
        if not any(outbound.classify(n) == "note" and (Path(repo) / n).is_file() for n in survivors):
            drop_record(path, "note_dropped")                  # no note, no record
    # a note the other machine removed takes its sidecar with it (the sidecar is derived from the note)
    for status, _mode, path in changes:
        if status == "D" and path not in gone and outbound.classify(path) == "note":
            sidecar = path[: -len(".md")] + outbound.SIDECAR_SUFFIX
            if sidecar not in changed_paths and git(repo, "ls-files", "-z", "--", sidecar).stdout.strip("\0"):
                git(repo, "rm", "-q", "-f", "--", sidecar)
    return dropped, reasons


def _idempotent_form(text: str) -> str:
    """The text with every session HASH masked (12 hex characters, as the gate writes it): what a shared copy
    and the gate's output must agree on. A session id that is not that hash is a real difference."""
    text = re.sub(r"session:[0-9a-f]{12}\b", "session:X", text)
    return re.sub(r"(?im)^(\s*session_id:\s*)['\"]?[0-9a-f]{12}['\"]?\s*$", r"\1X", text)


def _why_not(repo: Path, status: str, mode: str, path: str, policy: Any, scan: Any) -> str | None:
    if path == ".gitignore":
        return "ignore_file"                                   # never taken: each machine keeps its own
    if outbound.classify(path) not in ("note", "sidecar"):
        return "path"
    if status == "D":
        return None                                            # a removal is always safe to take
    if mode not in _REGULAR:
        return "not_a_regular_file"
    decision = outbound.gate(Path(repo) / path, Path(repo), policy=policy, scan=scan)
    if not decision.allowed:
        return decision.reasons[0] if decision.reasons else "held"
    # The gate also allows a note after it removed what must not be shared. The copy is committed as it
    # arrived, never as cleaned (two machines would then never end with the same file), so a note the gate
    # would change is not taken. The one rewrite that is not a change is the session hash: the gate hashes
    # a session id again every time it runs, so a copy that was already shared always differs there.
    text, _ = outbound.read_capped(Path(repo) / path)
    if text is None:
        return "unreadable"
    if decision.private_stripped:
        return "private_span"
    if _idempotent_form(text) != _idempotent_form(decision.text):
        return "rewritten"
    return None


def recover(repo: Path) -> bool:
    """Clean up what a crashed run left behind (a merge in progress, a stuck mark) before anything else commits.
    False when the cleanup could not be done (sync stops, and sync status shows merge_stuck)."""
    old = _safe_head(repo)
    if _merging(repo) or stuck(repo):
        return _restore(repo, old)
    return True


def retake(repo: Path, ref: str, paths: list[str], policy: Any, scan: Any) -> int:
    """Look again, under the current policy, at paths this machine did not take: when it now accepts the hub's
    version of one (the policy changed), take it. Returns how many paths were taken. Same all-or-nothing rule as
    a merge: a failure restores the repo and raises. The caller holds the outbox lock."""
    repo = Path(repo)
    old = _head(repo)
    try:
        present = set(git(repo, "ls-tree", "-r", "-z", "--name-only", ref, "--", *paths).stdout.split("\0")) - {""} if paths else set()
        for path in sorted(present):
            git(repo, "checkout", ref, "--", path)
        _gate_merged_tree(repo, old, policy, scan, ref=ref)
        taken = [p for p in git(repo, "diff", "--cached", "--name-only", "-z", old).stdout.split("\0") if p]
        if taken:
            git(repo, "commit", "-q", "-m", "sync: take paths this machine now accepts")
        return len(taken)
    except BaseException:
        _restore(repo, old)
        raise


def merge_ref(
    repo: Path, ref: str, *, policy: Any = None, scan: Any = None, before_commit: Any = None,
) -> MergeResult:
    """Merge ref into the checked-out branch with the driver. See the module docstring.

    The caller must hold the outbox lock (outbox._locked), so no commit on write is halfway while the work
    tree is merged and, on failure, reset: sync now takes it around this call."""
    repo = Path(repo)
    if policy is None:
        policy = outbound.load_stored_policy()
    old = _head(repo)                                          # during a merge HEAD is still the pre-merge head
    if _merging(repo) or stuck(repo):                          # a crashed run left a half merge: drop it
        if not _restore(repo, old):
            return MergeResult(False, "cleanup", old_head=old, new_head=_safe_head(repo))
    _clear_spool(repo)
    try:
        return _merge(repo, ref, old, policy, scan, before_commit)
    except Exception:  # noqa: BLE001  (whatever failed, the repo ends exactly as it was)
        return _fail(repo, old, "error")
    except BaseException:
        _restore(repo, old)
        raise


def _safe_head(repo: Path) -> str:
    try:
        return _head(repo)
    except OutboxError:
        return ""


def _fail(repo: Path, old: str, reason: str) -> MergeResult:
    if not _restore(repo, old):
        return MergeResult(False, "cleanup", old_head=old, new_head=_safe_head(repo))
    return MergeResult(False, reason, old_head=old, new_head=old)


def _merge(repo: Path, ref: str, old: str, policy: Any, scan: Any, before_commit: Any = None) -> MergeResult:
    started = git(repo, "merge", "--no-ff", "--no-commit", "-X", "no-renames", ref, check=False)
    if not _merging(repo):
        if started.returncode == 0:                            # already up to date
            return MergeResult(True, old_head=old, new_head=old)
        return _fail(repo, old, "git")
    kept: list[dict[str, Any]] = []
    for path, stages in _unmerged(repo).items():
        if {"2", "3"} <= stages:
            return _fail(repo, old, "unresolved")              # the driver failed on a path both sides changed
        entry = _keep_the_edit(repo, stages, path)
        if entry is not None:
            kept.append(entry)
    if _unmerged(repo):
        return _fail(repo, old, "unresolved")
    conflicts, false, record_notes, blocked = _collect(repo, kept)
    dropped, dropped_paths = _gate_merged_tree(repo, old, policy, scan, record_notes, blocked, ref)
    if before_commit is not None:
        before_commit(dropped_paths, old)                      # bookkeeping first: a stop later must not lose it
    git(repo, "commit", "-q", "-m", "sync: merge")
    _clear_spool(repo)
    return MergeResult(True, conflicts=conflicts - len(kept), false_conflicts=false, kept_edit=len(kept),
                       dropped=sum(dropped.values()), dropped_by_reason=dict(sorted(dropped.items())),
                       dropped_paths=dropped_paths, old_head=old, new_head=_head(repo))
