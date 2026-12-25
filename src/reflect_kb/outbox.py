"""Outbox: a local git repo of SHARED copies of notes, committed on every write (slice 3a).

The outbox is not the KB. It lives in its own private folder under the state dir (never
~/.learnings, and init refuses a folder inside the KB). It holds outbound.gate()'s
Decision.text only: a shared copy that differs from the local note (private spans removed,
ids hashed, paths relative). A shared copy is never written back over a local note: nothing
here opens a KB file for writing.

Commit on write: after a note is written, commit_on_write gates it. Allowed, the shared copy
is written and committed to host/<id> (one commit per write; a note and its sidecar travel
together). Held, and an earlier copy is in the outbox, the copy is removed in a commit; the
reason stays in the local held.json and only counts are shown. Git history keeps the earlier
shared version: removal stops sharing, it does not scrub what was already committed.

A failed commit never blocks or undoes the write: the note is queued (sync_queue) and the
next successful commit retries it. With sync.enabled off (the default) nothing here starts a
process, writes state or touches git.

No network: git runs only through git(), which allows a short list of local subcommands.
init refuses anything that looks like a URL. Merge driver, sync now and reindex are slice 3b.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from reflect_kb import _filelock, outbound
from reflect_kb.plugin_scripts import plugin_module

BRANCH_PREFIX = "host/"
HOST_ID_RE = re.compile(r"[0-9a-f]{16}")
LOCK_WAIT_S = 15.0
RETRY_BATCH = 20
GIT_TIMEOUT_S = 30

# Local subcommands only. push, fetch, pull, clone, remote and friends are absent on purpose.
ALLOWED_GIT = frozenset({"init", "config", "add", "rm", "ls-files", "diff", "commit"})

_URLISH = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://|^[^/\\\s]+@[^/\\\s]+:|^[A-Za-z0-9.\-]{2,}:[^/\\]")


class OutboxError(RuntimeError):
    """The outbox cannot do what was asked (git failed, a bad folder, a corrupt state file)."""


class RemoteRefused(OutboxError):
    """A URL where a local folder was expected: remote sync arrives in slice 4."""


def _queue() -> Any:
    return plugin_module("sync_queue")


def sync_dir() -> Path:
    return _queue().sync_dir()


def enabled() -> bool:
    return bool(plugin_module("reflect_config").sync_enabled())


# ---------------------------------------------------------------------------
# State: host id, outbox location, held counts, commit counters
# ---------------------------------------------------------------------------


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.chmod(0o700)
    return path


def _write_state(path: Path, text: str) -> None:
    """Atomic, private (0600) write of a small state file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def host_id() -> str:
    """The one id of this machine: generated on first use, then read back for good."""
    folder = _private_dir(sync_dir())
    path = folder / "host-id"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_hex(8) + "\n")
    value = path.read_text(encoding="utf-8").strip()
    if not HOST_ID_RE.fullmatch(value):
        raise OutboxError("the host id file is damaged; restore it or remove it by hand")
    return value


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def outbox_repo() -> Path | None:
    """The initialised outbox folder, or None."""
    try:
        text = (sync_dir() / "outbox-path").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    repo = Path(text)
    return repo if text and (repo / ".git").is_dir() else None


@contextlib.contextmanager
def _locked(wait_s: float = LOCK_WAIT_S):
    handle = open(sync_dir() / "outbox.lock", "a+")  # noqa: SIM115  (closed in the finally below)
    deadline = time.monotonic() + wait_s
    while True:
        try:
            _filelock.lock(handle, blocking=False)
            break
        except (BlockingIOError, OSError) as exc:
            if time.monotonic() >= deadline:
                handle.close()
                raise OutboxError("another writer holds the outbox lock") from exc
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            _filelock.unlock(handle)
        finally:
            handle.close()


# ---------------------------------------------------------------------------
# git: local subcommands only
# ---------------------------------------------------------------------------


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return env


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run one allowed git subcommand in repo. Anything else raises before a process starts."""
    sub = next((a for a in args if not a.startswith("-")), "")
    if sub not in ALLOWED_GIT:
        raise OutboxError(f"git {sub or '(none)'} is not allowed in the outbox")
    binary = shutil.which("git")
    if binary is None:
        raise OutboxError("git is not installed")
    cmd = [binary, "-C", str(repo),
           "-c", f"core.hooksPath={os.devnull}", "-c", "commit.gpgsign=false",
           "-c", "user.name=reflect-sync", "-c", "user.email=reflect-sync@localhost",
           "-c", "core.autocrlf=false", "-c", "core.quotepath=off", "-c", "gc.auto=0", *args]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                              check=False, env=_git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise OutboxError(f"git {sub} could not run") from exc
    if check and done.returncode != 0:
        raise OutboxError(f"git {sub} failed (exit {done.returncode})")
    return done


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _inside(inner: Path, outer: Path) -> bool:
    return inner == outer or outer in inner.parents


def init_local(target: str | os.PathLike[str] | None, kb: Path) -> Path:
    """Create (or re-use) the outbox repo in a local folder and give it its host branch.

    target defaults to <state>/sync/outbox. A URL is refused. The folder may not be the KB,
    inside it, or hold it. An existing folder must be empty or already this machine's outbox.
    """
    text = os.fspath(target) if target is not None else ""
    if text and _URLISH.match(text) and not re.match(r"^[A-Za-z]:[\\/]", text):
        raise RemoteRefused("remote sync arrives in slice 4: only a local folder is accepted")
    host = host_id()
    folder = Path(text).expanduser() if text else sync_dir() / "outbox"
    repo = Path(os.path.abspath(folder))
    real, kb_real = repo.resolve(), Path(kb).resolve()
    if _inside(real, kb_real) or _inside(kb_real, real):
        raise OutboxError("the outbox must be a folder of its own, outside the KB")
    recorded = outbox_repo()
    if recorded is not None and recorded.resolve() != real:
        raise OutboxError("this machine already has an outbox in another folder")
    if recorded is None and repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
        raise OutboxError("that folder is not empty and is not an outbox")
    _private_dir(repo)
    if not (repo / ".git").is_dir():
        git(repo, "init", "-q", f"--initial-branch={BRANCH_PREFIX}{host}", "--template=")
        git(repo, "config", "reflect.outbox", "true")
        (repo / ".gitignore").write_text(outbound.kb_gitignore_text(), encoding="utf-8")
        git(repo, "add", "--", ".gitignore")
        git(repo, "commit", "-q", "-m", "sync: init")
        _note_commit(1)
    _write_state(sync_dir() / "outbox-path", str(repo) + "\n")
    return repo


def _note_commit(count: int) -> None:
    path = sync_dir() / "state.json"
    state = _read_json(path, {})
    state["commits"] = int(state.get("commits", 0)) + count
    state["last_commit"] = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    _write_state(path, json.dumps(state))


# ---------------------------------------------------------------------------
# commit on write
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    committed: bool = False
    held: list[str] = field(default_factory=list)   # the note's hold reasons (empty: shared)


def _rel(kb: Path, path: Path) -> str:
    rel = Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(kb))).as_posix()
    if outbound.classify(rel) not in ("note", "sidecar"):
        raise ValueError("not a note")
    return rel


def _write_copy(repo: Path, rel: str, text: str) -> bool:
    """Write the shared copy; True when the outbox bytes changed."""
    dest = repo / rel
    data = text.encode("utf-8")
    try:
        if dest.read_bytes() == data:
            return False
    except OSError:
        pass
    _private_dir(dest.parent)
    _write_state(dest, text)
    return True


def _tracked(repo: Path, rels: list[str]) -> set[str]:
    return set(git(repo, "ls-files", "-z", "--", *rels).stdout.split("\0")) - {""}


def _commit_note(repo: Path, kb: Path, note: Path, policy: Any, scan: Any) -> Outcome:
    rel_note = _rel(kb, note)
    sidecar = note.with_name(note.stem + outbound.SIDECAR_SUFFIX)
    rel_side = _rel(kb, sidecar)
    if policy is None:
        policy = outbound.load_policy()
    d_note = outbound.gate(note, kb, policy=policy, scan=scan)
    if sidecar.is_file():
        d_side = outbound.gate(sidecar, kb, policy=policy, scan=scan, _notes={note: d_note})
    else:
        d_side = outbound.Decision(False, ["absent"], "", "sidecar")
    items = [(rel_note, d_note), (rel_side, d_side)]
    tracked = _tracked(repo, [rel_note, rel_side])
    changed: list[tuple[str, str]] = []
    for rel, decision in items:
        if decision.allowed:
            if _write_copy(repo, rel, decision.text):
                changed.append((rel, "edit" if rel in tracked else "add"))
            git(repo, "add", "--", rel)
        elif rel in tracked:
            git(repo, "rm", "-q", "-f", "--", rel)
            changed.append((rel, "remove"))
        else:
            (repo / rel).unlink(missing_ok=True)
    _record_held(rel_note, d_note)
    rels = [rel for rel, decision in items if decision.allowed or rel in tracked]   # git knows these paths
    if not rels or git(repo, "diff", "--cached", "--quiet", "--", *rels, check=False).returncode == 0:
        return Outcome(False, d_note.reasons)
    verb, label = next(((v, r) for r, v in changed), ("edit", rel_note))
    git(repo, "commit", "-q", "-m", f"sync: {verb} {label}", "--", *rels)
    _note_commit(1)
    return Outcome(True, d_note.reasons)


def _record_held(rel_note: str, decision: outbound.Decision) -> None:
    path = sync_dir() / "held.json"
    held = _read_json(path, {})
    if decision.allowed:
        if held.pop(rel_note, None) is None:
            return
    else:
        if held.get(rel_note) == decision.reasons:
            return
        held[rel_note] = decision.reasons
    _write_state(path, json.dumps(held, sort_keys=True))


def _attempt(repo: Path, kb: Path, note: Path, policy: Any, scan: Any) -> Outcome | None:
    """One commit for one note; None (and the note queued) when it could not be done."""
    queue = _queue()
    try:
        outcome = _commit_note(repo, kb, note, policy, scan)
    except Exception:  # noqa: BLE001  (a failed commit must never block the write)
        with contextlib.suppress(Exception):
            queue.enqueue(note)
        return None
    queue.forget(note)
    return outcome


def commit_on_write(kb: Path, note: Path, *, policy: Any = None, scan: Any = None) -> str:
    """Gate a note that was just written and commit its shared copy. Never raises.

    Returns "off", "not-initialised", "outside", "committed", "unchanged" or "queued".
    """
    try:
        if not enabled():
            return "off"
        repo = outbox_repo()
        if repo is None:
            return "not-initialised"
        kb, note = Path(kb), Path(note)
        try:
            _rel(kb, note)
        except ValueError:
            return "outside"
        with _locked():
            outcome = _attempt(repo, kb, note, policy, scan)
            if outcome is None:
                return "queued"
            _retry_pending(repo, kb, note, policy, scan)
            return "committed" if outcome.committed else "unchanged"
    except Exception:  # noqa: BLE001
        with contextlib.suppress(Exception):
            _queue().enqueue(note)
        return "queued"


def _retry_pending(repo: Path, kb: Path, current: Path, policy: Any, scan: Any) -> None:
    for note in _queue().pending()[:RETRY_BATCH]:
        if Path(os.path.abspath(note)) == Path(os.path.abspath(current)):
            continue
        try:
            _rel(kb, note)
        except ValueError:
            continue                                   # another KB's note: not ours to retry here
        if _attempt(repo, kb, note, policy, scan) is None:
            return                                     # git still fails: stop, keep the rest queued


def commit_existing(kb: Path, *, policy: Any = None, scan: Any = None) -> dict[str, Any]:
    """Gate and commit every note already in the KB (one commit each). Counts only."""
    repo = outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    kb = Path(kb)
    notes: list[Path] = []
    for root, dirs, files in os.walk(kb / outbound.DOCUMENTS_DIR, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            path = Path(root) / name
            if outbound.classify(path.relative_to(kb).as_posix()) == "note":
                notes.append(path)
    committed = failed = held_notes = 0
    held: Counter[str] = Counter()
    with _locked():
        for note in notes:
            outcome = _attempt(repo, kb, note, policy, scan)
            if outcome is None:
                failed += 1
                continue
            committed += outcome.committed
            held_notes += bool(outcome.held)
            held.update(outcome.held)
    return {"notes": len(notes), "committed": committed, "held_notes": held_notes,
            "held_by_reason": dict(sorted(held.items())), "failed": failed}


# ---------------------------------------------------------------------------
# status (counts only)
# ---------------------------------------------------------------------------


def _count(folder: Path, suffix: str) -> int:
    return sum(1 for _ in folder.rglob(f"*{suffix}")) if folder.is_dir() else 0


def status() -> dict[str, Any]:
    """Counts only: no titles, no paths, no hold detail beyond the reason names."""
    repo = outbox_repo()
    held = _read_json(sync_dir() / "held.json", {})
    by_reason: Counter[str] = Counter(r for reasons in held.values() for r in reasons)
    state = _read_json(sync_dir() / "state.json", {})
    docs = repo / outbound.DOCUMENTS_DIR if repo else Path(os.devnull)
    sidecars = _count(docs, outbound.SIDECAR_SUFFIX)
    return {
        "enabled": enabled(),
        "initialised": repo is not None,
        "shared": {"notes": _count(docs, ".md"), "sidecars": sidecars},
        "held": {"total": len(held), "by_reason": dict(sorted(by_reason.items()))},
        "pending": len(_queue().pending()),
        "commits": int(state.get("commits", 0)),
        "last_commit": state.get("last_commit"),
    }
