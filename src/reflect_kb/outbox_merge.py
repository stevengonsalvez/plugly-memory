"""Merging two outbox histories (slice 3b): the repo-level half of the merge driver.

merge_ref(repo, ref) merges another machine's branch into the one checked out, with the
frontmatter-aware driver of sync_merge, and never lets a conflict marker reach a commit: a path
that one side deleted ends deleted (a hold on one machine stands), every other unresolved path or any
marker line in the result aborts the merge and leaves the repo exactly as it was. Conflicts the
driver resolved are written to conflicts/<uid>.yaml and committed with the merge.

Local only: this module runs no fetch and no push, and talks to no remote.
"""

from __future__ import annotations

import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

from reflect_kb import outbound, sync_merge
from reflect_kb.outbox import OutboxError, git

DRIVER_MODULE = "reflect_kb.sync_merge"
MARKER_RE = r"^(<{7}|>{7})( |$)"          # a line git writes around an unresolved hunk
_CONFLICTS_DIR = "conflicts"


@dataclass
class MergeResult:
    ok: bool
    reason: str | None = None             # "markers", "unresolved" or "git" when not ok
    conflicts: int = 0                    # same-key and body clashes the driver resolved
    false_conflicts: int = 0              # edits plain git would have stopped on, merged cleanly
    deleted_wins: int = 0                 # notes one machine removed and the other edited
    old_head: str = ""
    new_head: str = ""


def _driver(mode: str) -> str:
    return f"{shlex.quote(sys.executable)} -m {DRIVER_MODULE} {mode} %O %A %B %P"


def configure_driver(repo: Path) -> None:
    """Point git at the driver (repo-local config) and say which files it merges (info/attributes)."""
    for name, mode in (("reflect-note", "note"), ("reflect-sidecar", "sidecar"), ("reflect-conflicts", "conflicts")):
        git(repo, "config", f"merge.{name}.name", f"reflect {mode} merge")
        git(repo, "config", f"merge.{name}.driver", _driver(mode))
    lower_md, lower_yaml = "*[.][mM][dD]", f"*{_any_case('.entities.yaml')}"
    attributes = (
        f"documents/{lower_md} merge=reflect-note\n"
        f"documents/**/{lower_md} merge=reflect-note\n"
        f"documents/{lower_yaml} merge=reflect-sidecar\n"
        f"documents/**/{lower_yaml} merge=reflect-sidecar\n"
        f"{_CONFLICTS_DIR}/*.yaml merge=reflect-conflicts\n"
    )
    info = Path(repo) / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_text(attributes, encoding="utf-8")


def _any_case(text: str) -> str:
    return "".join(f"[{c.upper()}{c.lower()}]" if c.isalpha() else c for c in text)


def _spool_dir(repo: Path) -> Path:
    return Path(repo) / ".git" / sync_merge.SPOOL_DIR


def _clear_spool(repo: Path) -> None:
    folder = _spool_dir(repo)
    if folder.is_dir():
        for entry in folder.iterdir():
            entry.unlink()


def _head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def _merging(repo: Path) -> bool:
    return (Path(repo) / ".git" / "MERGE_HEAD").exists()


def _abort(repo: Path, old: str, reason: str) -> MergeResult:
    if _merging(repo):
        git(repo, "merge", "--abort", check=False)
    if _merging(repo) or _head(repo) != old:             # belt and braces: the repo must be exactly as it was
        git(repo, "reset", "-q", "--hard", old, check=False)
    _clear_spool(repo)
    return MergeResult(False, reason, old_head=old, new_head=_head(repo))


def _unmerged(repo: Path) -> dict[str, set[str]]:
    """Path -> the index stages present (1 base, 2 ours, 3 theirs) for every unmerged path."""
    out = git(repo, "ls-files", "-u", "-z").stdout.split("\0")
    stages: dict[str, set[str]] = {}
    for entry in filter(None, out):
        meta, _, path = entry.partition("\t")
        stages.setdefault(path, set()).add(meta.split()[2])
    return stages


def _has_markers(repo: Path) -> bool:
    found = git(repo, "grep", "--cached", "-q", "-E", MARKER_RE, "--", outbound.DOCUMENTS_DIR, _CONFLICTS_DIR,
                check=False)
    return found.returncode == 0


def _safe_name(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", uid)[:80] or "note"


def _collect(repo: Path) -> tuple[int, int]:
    """Write the driver's spooled conflicts to conflicts/<uid>.yaml and stage them: (conflicts, false)."""
    import json

    by_uid: dict[str, list[dict]] = {}
    false = conflicts = 0
    folder = _spool_dir(repo)
    for entry in sorted(folder.iterdir()) if folder.is_dir() else []:
        data = json.loads(entry.read_text(encoding="utf-8"))
        if entry.name.startswith("false-"):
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


def merge_ref(repo: Path, ref: str) -> MergeResult:
    """Merge ref into the checked-out branch with the driver. See the module docstring."""
    repo = Path(repo)
    old = _head(repo)
    _clear_spool(repo)
    started = git(repo, "merge", "--no-ff", "--no-commit", "-X", "no-renames", ref, check=False)
    if not _merging(repo):
        if started.returncode == 0:                      # already up to date
            return MergeResult(True, old_head=old, new_head=old)
        return _abort(repo, old, "git")
    deleted = 0
    for path, stages in _unmerged(repo).items():
        if {"2", "3"} <= stages:
            return _abort(repo, old, "unresolved")       # the driver failed on a path both sides changed
        git(repo, "rm", "-q", "-f", "--", path, check=False)       # one side removed it: the hold stands
        deleted += 1
    if _unmerged(repo):
        return _abort(repo, old, "unresolved")
    conflicts, false = _collect(repo)
    if _has_markers(repo):
        return _abort(repo, old, "markers")
    git(repo, "commit", "-q", "-m", "sync: merge")
    _clear_spool(repo)
    return MergeResult(True, conflicts=conflicts, false_conflicts=false, deleted_wins=deleted,
                       old_head=old, new_head=_head(repo))
