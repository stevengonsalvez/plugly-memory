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

import json
import re
import shlex
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from reflect_kb import outbound, sync_merge
from reflect_kb.outbox import OutboxError, git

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


def _restore(repo: Path, old: str) -> None:
    """Put the index, the work tree, HEAD and the spool exactly as they were before the merge."""
    if _merging(repo):
        git(repo, "merge", "--abort", check=False)
    git(repo, "reset", "-q", "--hard", old, check=False)
    _clear_spool(repo)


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


def _collect(repo: Path, extra: list[dict[str, Any]]) -> tuple[int, int]:
    """Write the driver's spooled conflicts (and the delete-against-edit ones) to conflicts/<uid>.yaml and
    stage them: (conflicts, false conflicts)."""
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
    for uid, entries in by_uid.items():
        rel = f"{_CONFLICTS_DIR}/{_safe_name(uid)}.yaml"
        target = Path(repo) / rel
        existing = target.read_text(encoding="utf-8") if target.is_file() else ""
        new = sync_merge.render_conflicts(uid, entries)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(sync_merge.merge_conflicts(None, existing, new), encoding="utf-8")
        git(repo, "add", "--", rel)
    return conflicts, false


def _keep_the_edit(repo: Path, stages: set[str], path: str) -> dict[str, Any] | None:
    """One side removed a note the other edited: keep the edit. The record entry (None for a sidecar)."""
    git(repo, "checkout", "--ours" if "2" in stages else "--theirs", "--", path)
    git(repo, "add", "--", path)
    if outbound.classify(path) != "note":
        return None
    text = (Path(repo) / path).read_text(encoding="utf-8", errors="replace")
    return {"uid": sync_merge._uid_of(text, path), "path": path, "entry": {"kind": "deleted"}}


def _drop(repo: Path, old: str, path: str, in_old: bool) -> None:
    """Do not take this path: this machine's copy stays, and a path it never had is removed again."""
    if in_old:
        git(repo, "checkout", old, "--", path)
    else:
        git(repo, "rm", "-q", "-f", "--", path)


def _gate_merged_tree(repo: Path, old: str, policy: Any, scan: Any) -> Counter[str]:
    """Judge every path the merge changed against this machine's policy; drop what it would not take."""
    raw = git(repo, "diff", "--cached", "--raw", "-z", "--no-renames", old).stdout.split("\0")
    changes: list[tuple[str, str, str]] = []                  # (status, mode after, path)
    it = iter(filter(None, raw))
    for meta in it:
        path = next(it, "")
        fields = meta.lstrip(":").split()
        changes.append((fields[4][:1], fields[1], path))
    paths = [p for _, _, p in changes]
    in_old = set(git(repo, "ls-tree", "-r", "-z", "--name-only", old, "--", *paths).stdout.split("\0")) - {""} if paths else set()
    dropped: Counter[str] = Counter()
    for status, mode, path in changes:
        reason = _why_not(repo, status, mode, path, policy, scan)
        if reason:
            dropped[reason] += 1
            _drop(repo, old, path, path in in_old)
    return dropped


def _why_not(repo: Path, status: str, mode: str, path: str, policy: Any, scan: Any) -> str | None:
    if path == ".gitignore":
        return "ignore_file"                                   # never taken: each machine keeps its own
    parts = Path(path).parts
    is_record = len(parts) == 2 and parts[0] == _CONFLICTS_DIR and path.endswith(".yaml")
    kind = outbound.classify(path)
    if not is_record and kind not in ("note", "sidecar"):
        return "path"
    if status == "D":
        return None                                            # a removal is always safe to take
    if mode not in _REGULAR:
        return "not_a_regular_file"
    if is_record:
        text = (Path(repo) / path).read_text(encoding="utf-8", errors="replace")
        hits = outbound.secret_reasons([text], scan, allow_without_scanner=policy.allow_without_gitleaks)
        return hits[0] if hits else None
    decision = outbound.gate(Path(repo) / path, Path(repo), policy=policy, scan=scan)
    return None if decision.allowed else (decision.reasons[0] if decision.reasons else "held")


def merge_ref(repo: Path, ref: str, *, policy: Any = None, scan: Any = None) -> MergeResult:
    """Merge ref into the checked-out branch with the driver. See the module docstring."""
    repo = Path(repo)
    if policy is None:
        policy = outbound.load_stored_policy()
    if _merging(repo):                                         # a crashed run left a half merge: drop it
        git(repo, "merge", "--abort", check=False)
        git(repo, "reset", "-q", "--hard", "HEAD", check=False)
    old = _head(repo)
    _clear_spool(repo)
    try:
        return _merge(repo, ref, old, policy, scan)
    except Exception:  # noqa: BLE001  (whatever failed, the repo ends exactly as it was)
        _restore(repo, old)
        return MergeResult(False, "error", old_head=old, new_head=old)
    except BaseException:
        _restore(repo, old)
        raise


def _fail(repo: Path, old: str, reason: str) -> MergeResult:
    _restore(repo, old)
    return MergeResult(False, reason, old_head=old, new_head=old)


def _merge(repo: Path, ref: str, old: str, policy: Any, scan: Any) -> MergeResult:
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
    conflicts, false = _collect(repo, kept)
    dropped = _gate_merged_tree(repo, old, policy, scan)
    git(repo, "commit", "-q", "-m", "sync: merge")
    _clear_spool(repo)
    return MergeResult(True, conflicts=conflicts - len(kept), false_conflicts=false, kept_edit=len(kept),
                       dropped=sum(dropped.values()), dropped_by_reason=dict(sorted(dropped.items())),
                       old_head=old, new_head=_head(repo))
