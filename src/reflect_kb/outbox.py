"""Outbox: a local git repo of SHARED copies of notes, committed on every write (slice 3a).

The outbox is not the KB. It lives in its own private folder under the state dir (never
~/.learnings, and init refuses a folder inside the KB). It holds outbound.gate()'s
Decision.text only: a shared copy that differs from the local note (private spans removed,
ids hashed, paths relative). A shared copy is never written back over a local note: nothing
here opens a KB file for writing. The outbox is bound to the one KB it was initialised for;
a write or a bulk commit from any other KB never touches it.

Commit on write: after a note is written, commit_on_write gates it. Allowed, the shared copy
is written and committed to host/<id> (one commit per write; a note and its sidecar travel
together). Held, and the earlier copy is in HEAD, the copy is removed in a commit; the
reason stays in the local held.json and only counts are shown. Git history keeps the earlier
shared version: removal stops sharing, it does not scrub what was already committed.

Never block a write: the note is saved before anything here runs. A failed commit queues the
note (sync_queue), and a retry gates it again under the same policy as every other write: the
one stored with the outbox (policy.json, resolved from the user-level config at init and by
policy --refresh), never a config file, variable or folder of the writer (a ./.reflect.toml
that sets any sync.* key, or a set REFLECT_SYNC_EXCLUDE_PROJECTS, makes sync refuse). A queue entry is cleared only when HEAD matches
the gate's decision and nobody queued the note again meanwhile. With sync.enabled off (the default) nothing here starts a
process, writes state or touches git.

No network: git runs only through git(), which allows a short list of local subcommands.
init refuses anything that looks like a URL. Merge driver, sync now and reindex are slice 3b.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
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
ALLOWED_GIT = frozenset({
    "init", "config", "add", "rm", "reset", "ls-files", "ls-tree", "diff", "commit", "merge", "rev-parse", "checkout",
    "cat-file", "read-tree", "update-index", "write-tree", "commit-tree", "log", "rev-list", "diff-tree", "merge-base", "for-each-ref", "update-ref", "symbolic-ref", "hash-object",
})
SIGNING_DIR = "signing"                    # <state>/sync/signing: this machine's key (see outbox_trust)
NO_SIGN = "--no-gpg-sign"                  # only the shared root commit: it must be the same commit on every machine

# Every outbox starts from this one commit (empty tree, fixed author, fixed date, fixed message), so it has
# the same id on every machine and two independently initialised outboxes have a common ancestor to merge from.
ROOT_MESSAGE = "sync: root"
ROOT_ENV = {
    "GIT_AUTHOR_NAME": "reflect-sync", "GIT_AUTHOR_EMAIL": "reflect-sync@localhost",
    "GIT_COMMITTER_NAME": "reflect-sync", "GIT_COMMITTER_EMAIL": "reflect-sync@localhost",
    "GIT_AUTHOR_DATE": "1970-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "1970-01-01T00:00:00+0000",
}

_URLISH = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://|^[^/\\\s]+@[^/\\\s]+:|^[A-Za-z0-9.\-]{2,}:[^/\\]")


class OutboxError(RuntimeError):
    """The outbox cannot do what was asked (git failed, a bad folder, a corrupt state file)."""


class PolicyStoredError(OutboxError):
    """policy --refresh stored the new policy but the reconcile under it could not run."""


class RemoteRefused(OutboxError):
    """A URL where a local folder was expected: remote sync arrives in slice 4."""


def _queue() -> Any:
    return plugin_module("sync_queue")


def sync_dir() -> Path:
    return _queue().sync_dir()


def enabled() -> bool:
    return bool(plugin_module("reflect_config").sync_enabled())


# ---------------------------------------------------------------------------
# State: host id, binding, held counts, synced digests, counters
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
    text = _queue().read_config().get("outbox")
    repo = Path(text) if isinstance(text, str) and text else None
    return repo if repo is not None and (repo / ".git").is_dir() else None


def bound_kb() -> Path | None:
    """The canonical root of the one KB this outbox serves."""
    return _queue().bound_kb()


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _update_state(**add: int) -> None:
    path = sync_dir() / "state.json"
    state = _read_json(path, {})
    for key, n in add.items():
        state[key] = int(state.get(key, 0)) + n
    if "commits" in add:
        state["last_commit"] = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    if "syncs" in add:
        state["last_sync"] = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    for counter, stamp in (("pushes", "last_push"), ("pulls", "last_pull")):
        if counter in add:
            state[stamp] = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    _write_state(path, json.dumps(state))


def _previous_hub_status() -> dict | None:
    """How many machines of the set have not been seen on the new remote yet (never an address)."""
    previous = _queue().read_config().get("previous_hub")
    if not isinstance(previous, dict) or not isinstance(previous.get("pending"), list):
        return None
    return {"pending": len(previous["pending"])}


def _lock_file(repo: Path) -> Path:
    return repo / ".git" / "index.lock"


def _stale_git_lock(repo: Path) -> bool:
    """A git index.lock older than the git timeout: a killed git left it, and every add would fail."""
    try:
        return time.time() - _lock_file(repo).stat().st_mtime > GIT_TIMEOUT_S
    except OSError:
        return False


@contextlib.contextmanager
def _locked(repo: Path | None = None, wait_s: float | None = None):
    """The outbox lock. Holding it, we are the only git user of the outbox, so a stale index.lock is ours to clear."""
    handle = open(sync_dir() / "outbox.lock", "a+")  # noqa: SIM115  (closed in the finally below)
    deadline = time.monotonic() + (LOCK_WAIT_S if wait_s is None else wait_s)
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
        if repo is not None and _stale_git_lock(repo):
            with contextlib.suppress(OSError):
                _lock_file(repo).unlink()
                _update_state(stale_locks_cleared=1)
        if repo is not None and (repo / ".git").is_dir():
            from reflect_kb import outbox_merge

            with contextlib.suppress(Exception):
                outbox_merge.ensure_driver(repo)       # reinstalled when missing or built for another interpreter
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
    # GIT_LITERAL_PATHSPECS: a note called [ab].md or a*.md is that file, never a pattern that matches others
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_LITERAL_PATHSPECS="1")
    env.pop("SSH_AUTH_SOCK", None)         # signing uses the key file, never an agent
    return env


def git(
    repo: Path, *args: str, check: bool = True, env: dict[str, str] | None = None, extra: tuple[str, ...] = (),
    input: bytes | None = None, raw: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """Run one allowed git subcommand in repo. Anything else raises before a process starts."""
    sub = next((a for a in args if not a.startswith("-")), "")
    if sub not in ALLOWED_GIT:
        raise OutboxError(f"git {sub or '(none)'} is not allowed in the outbox")
    return _run_git(repo, args, check=check, env=env, extra=extra, input=input, raw=raw)


def _author_email() -> str:
    """The commit author: this machine's host id, so a note's source machine can be read back from the history."""
    try:
        value = (sync_dir() / "host-id").read_text(encoding="utf-8").strip()
    except OSError:
        return "reflect-sync@localhost"
    return f"host-{value}@reflect-sync.invalid" if HOST_ID_RE.fullmatch(value) else "reflect-sync@localhost"


def cat_blobs(repo: Path, specs: list[str]) -> dict[str, bytes]:
    """spec -> content for each object that exists, with one git process (git cat-file --batch). A git failure, or
    output that ends before every requested object has its record, raises: only an explicit "missing" is a gap."""
    if not specs:
        return {}
    done = git(repo, "cat-file", "--batch", input="".join(f"{s}\n" for s in specs).encode(), raw=True, check=False)
    data, found, pos = done.stdout, {}, 0
    for spec in specs:
        end = data.find(b"\n", pos)
        head = data[pos:end].split() if end >= 0 else []
        if len(head) < 2 or not (head[1] == b"missing" or (len(head) == 3 and head[2].isdigit())):
            raise OutboxError("git cat-file stopped early: nothing was checked")
        pos = end + 1
        if head[1] != b"missing":
            size = int(head[2])
            if pos + size > len(data):
                raise OutboxError("git cat-file stopped early: nothing was checked")
            found[spec] = data[pos:pos + size]
            pos += size + 1
    if done.returncode != 0:
        raise OutboxError("git cat-file failed: nothing was checked")
    return found


def blob_sizes(repo: Path, specs: list[str]) -> dict[str, int]:
    """spec -> size in bytes for each object that exists (git cat-file --batch-check: nothing is read). A git failure raises."""
    if not specs:
        return {}
    done = git(repo, "cat-file", "--batch-check", input="".join(f"{s}\n" for s in specs).encode(), check=False)
    if done.returncode != 0:
        raise OutboxError("git cat-file failed: nothing was checked")
    sizes: dict[str, int] = {}
    for spec, line in zip(specs, done.stdout.splitlines(), strict=False):
        head = line.split()
        if len(head) == 3 and head[2].isdigit():
            sizes[spec] = int(head[2])
    return sizes


def signing_key() -> Path | None:
    """This machine's private signing key, once sync init made it."""
    key = sync_dir() / SIGNING_DIR / "key"
    return key if key.is_file() else None


_REKEYING = False


def rekey_pending() -> bool:
    """A rekey stopped halfway: the key and id may be the new ones while the branch is still the old one."""
    return (sync_dir() / "rekey.json").exists()


def _signing_config(sub: str, args: tuple[str, ...]) -> tuple[str, ...]:
    """git settings that sign every commit with this machine's key. A commit that cannot be signed is refused
    (it is queued and retried like any failed commit): nothing is ever committed unsigned by accident."""
    if sub in ("commit", "commit-tree") and rekey_pending() and not _REKEYING and NO_SIGN not in args:
        raise OutboxError("a rekey did not finish: run reflect sync rekey")
    key = signing_key()
    if key is not None:
        return ("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "-c", "commit.gpgsign=true")
    if sub in ("commit", "commit-tree") and NO_SIGN not in args:
        raise OutboxError("this outbox has no signing key: run reflect sync init")
    return ("-c", "commit.gpgsign=false")


def _run_git(
    repo: Path, args: tuple[str, ...], *, check: bool = True, env: dict[str, str] | None = None,
    extra: tuple[str, ...] = (), input: bytes | None = None, raw: bool = False, timeout: float | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Run git with the outbox's fixed configuration. Callers choose the subcommand: git() only allows the
    local ones, outbox_sync._transfer is the one place that runs fetch and push, and only on a local path."""
    sub = next((a for a in args if not a.startswith("-")), "")
    binary = shutil.which("git")
    if binary is None:
        raise OutboxError("git is not installed")
    cmd = [binary, "-C", str(repo),
           "-c", f"core.hooksPath={os.devnull}", "-c", f"core.excludesFile={os.devnull}",
           "-c", f"core.attributesFile={os.devnull}", *_signing_config(sub, args),
           "-c", "core.symlinks=false",                 # git never makes a link in the outbox: a link becomes a plain file
           "-c", "user.name=reflect-sync", "-c", f"user.email={_author_email()}",
           "-c", "core.autocrlf=false", "-c", "core.quotepath=off", "-c", "gc.auto=0", *extra, *args]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=timeout or GIT_TIMEOUT_S, input=input,
                             check=False, env={**_git_env(), **(env or {})})
    except (OSError, subprocess.SubprocessError) as exc:
        raise OutboxError(f"git {sub} could not run") from exc
    # decoded by hand: text mode would turn a carriage return into a newline, also inside -z output, and
    # a path with one would be read as another path
    done = subprocess.CompletedProcess(
        out.args, out.returncode, out.stdout if raw else out.stdout.decode("utf-8", "surrogateescape"),
        out.stderr.decode("utf-8", "surrogateescape"))
    if check and done.returncode != 0:
        raise OutboxError(f"git {sub} failed (exit {done.returncode})")
    return done


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def outbox_ignore_text() -> str:
    """The KB ignore list, plus the two extra folders the outbox keeps: conflicts/ (records of merge clashes) and
    hosts/ (one small file per machine: its id and public key)."""
    return (outbound.kb_gitignore_text() + "!/conflicts/\n/conflicts/**\n!/conflicts/*.yaml\n"
            + "!/hosts/\n/hosts/**\n!/hosts/*.yaml\n")


def _inside(inner: Path, outer: Path) -> bool:
    return inner == outer or outer in inner.parents


def init_local(target: str | os.PathLike[str] | None, kb: Path) -> Path:
    """Create (or re-use) the outbox repo in a local folder, bind it to kb and give it its host branch.

    target defaults to the recorded outbox, else <state>/sync/outbox. A URL is refused. The folder
    may not be the KB, inside it, or hold it. An existing folder must be empty or already this
    machine's outbox. An outbox bound to one KB is never re-bound to another.
    """
    text = os.fspath(target) if target is not None else ""
    if text and _URLISH.match(text) and not re.match(r"^[A-Za-z]:[\\/]", text):
        raise RemoteRefused("remote sync arrives in slice 4: only a local folder is accepted")
    host = host_id()
    kb_real = _real(Path(kb))
    resolved = None
    if not (sync_dir() / "policy.json").is_file():     # resolved once, here; policy --refresh updates it
        try:
            resolved = outbound.load_policy(user_only=True)
        except outbound.OutboundConfigError as exc:
            raise OutboxError(f"the sync policy cannot be resolved: {exc}") from exc
    bound = bound_kb()
    if bound is not None and bound != kb_real:
        raise OutboxError("this machine's outbox is bound to another KB")
    recorded = outbox_repo()
    if not text and recorded is not None:
        repo = recorded
    else:
        repo = Path(os.path.abspath(Path(text).expanduser() if text else sync_dir() / "outbox"))
    real = _real(repo)
    if _inside(real, kb_real) or _inside(kb_real, real):
        raise OutboxError("the outbox must be a folder of its own, outside the KB")
    if recorded is not None and _real(recorded) != real:
        raise OutboxError("this machine already has an outbox in another folder")
    if recorded is None and repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
        raise OutboxError("that folder is not empty and is not an outbox")
    _private_dir(repo)
    ignore = repo / ".gitignore"
    wanted = outbox_ignore_text()
    from reflect_kb import outbox_hosts, outbox_trust

    with _locked(repo if (repo / ".git").is_dir() else None):
        made = outbox_trust.ensure_key(host)           # before the first commit that is signed
        if not outbox_trust._trust_path().exists():
            if not made:
                raise OutboxError("the trust list is missing: this machine starts again as a new one, run reflect sync rekey")
            outbox_trust.start_trust_list()
        if not (repo / ".git").is_dir():
            git(repo, "init", "-q", f"--initial-branch={BRANCH_PREFIX}{host}", "--template=")
            git(repo, "config", "reflect.outbox", "true")
            git(repo, "commit", "-q", NO_SIGN, "--allow-empty", "-m", ROOT_MESSAGE, env=ROOT_ENV)   # the same root everywhere, so never signed
            ignore.write_text(wanted, encoding="utf-8")
            git(repo, "add", "--", ".gitignore")
            outbox_hosts.stage_host_file(repo)             # the first signed commit also carries this machine's key
            git(repo, "commit", "-q", "-m", "sync: init")
            _update_state(commits=1)
        elif not ignore.is_file() or ignore.read_text(encoding="utf-8") != wanted:
            ignore.write_text(wanted, encoding="utf-8")
            git(repo, "add", "--", ".gitignore")
            git(repo, "commit", "-q", "-m", "sync: update ignore rules", "--", ".gitignore")
            _update_state(commits=1)
        from reflect_kb import outbox_merge

        outbox_hosts.commit_host_file(repo)            # this machine's id and public key (idempotent)
        outbox_merge.configure_driver(repo)            # the merge driver and the files it merges (idempotent)
        config = _read_json(sync_dir() / "config.json", {})        # keep what other commands recorded (the hub)
        config.update({"outbox": str(repo), "kb": str(kb_real)})
        _write_state(sync_dir() / "config.json", json.dumps(config))
        if resolved is not None:
            _store_policy(resolved)
    return repo


# ---------------------------------------------------------------------------
# commit on write
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    committed: bool = False
    held: list[str] = field(default_factory=list)   # the note's hold reasons (empty: shared)
    skipped: bool = False                           # superseded or suspended since it was checked: nothing published


class _Superseded(Exception):
    """The note's queue marker changed after the commit was checked: publish nothing."""


def _rel(kb: Path, path: Path) -> str:
    rel = Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(kb))).as_posix()
    if outbound.classify(rel) not in ("note", "sidecar"):
        raise ValueError("not a note")
    return rel


def _sidecar_of(note: Path) -> Path:
    return note.with_name(note.stem + outbound.SIDECAR_SUFFIX)


def _digest(note: Path) -> str:
    """What the local note and its sidecar held when they were gated (read before the gate reads them)."""
    h = hashlib.sha256()
    for path in (note, _sidecar_of(note)):
        text, why = outbound.read_capped(path)     # the gate's bounded read: never a pipe, a link or a huge file
        h.update((text if text is not None else f"\0{why}").encode("utf-8", "surrogatepass"))
        h.update(b"\0")
    return h.hexdigest()


def _write_copy(repo: Path, rel: str, text: str) -> None:
    dest = repo / rel
    data = text.encode("utf-8")
    try:
        if dest.read_bytes() == data:
            return
    except OSError:
        pass
    _private_dir(dest.parent)
    _write_state(dest, text)


def _in_head(repo: Path, rels: list[str]) -> set[str]:
    """Which of these paths the last commit holds (the index may hold a half-finished change)."""
    return set(git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *rels).stdout.split("\0")) - {""}


def _restore_paths(repo: Path, rels: list[str]) -> None:
    """Undo whatever a commit that did not publish staged or wrote for these paths, so a refused or
    failed edit never stays in the index or the work tree."""
    with contextlib.suppress(Exception):
        git(repo, "reset", "-q", "--", *rels, check=False)
        tracked = _in_head(repo, rels)
        for rel in rels:
            if rel in tracked:
                git(repo, "checkout", "-q", "HEAD", "--", rel, check=False)
            else:
                (repo / rel).unlink(missing_ok=True)


def _commit_note(repo: Path, kb: Path, note: Path, policy: Any, scan: Any, stamp: str = "") -> Outcome:
    rel_note = _rel(kb, note)
    sidecar = _sidecar_of(note)
    rel_side = _rel(kb, sidecar)
    rels_all = [rel_note, rel_side]
    existed = os.path.lexists(note)
    digest = _digest(note)
    d_note = outbound.gate(note, kb, policy=policy, scan=scan)
    if sidecar.is_file():
        d_side = outbound.gate(sidecar, kb, policy=policy, scan=scan, _notes={note: d_note})
    else:
        d_side = outbound.Decision(False, ["absent"], "", "sidecar")
    items = [(rel_note, d_note), (rel_side, d_side)]
    git(repo, "reset", "-q", "--", *rels_all)          # a failed earlier run may have left a staged change
    in_head = _in_head(repo, rels_all)
    published = False
    try:
        for rel, decision in items:
            if decision.allowed:
                _write_copy(repo, rel, decision.text)
                git(repo, "add", "--", rel)
            elif rel in in_head:
                git(repo, "rm", "-q", "-f", "--", rel)
            else:
                (repo / rel).unlink(missing_ok=True)
        rels = [rel for rel, decision in items if decision.allowed or rel in in_head]
        committed = False
        if rels:
            changed = git(repo, "diff", "--cached", "--name-only", "-z", "--", *rels).stdout.split("\0")
            changed = [c for c in changed if c]
            if changed:
                first = rel_note if rel_note in changed else changed[0]
                allowed = dict(items)[first].allowed
                verb = "remove" if not allowed else ("edit" if first in in_head else "add")
                try:
                    with _queue().publishing(note, stamp):     # checked and published under one hold of the queue lock
                        git(repo, "commit", "-q", "-m", f"sync: {verb} {first}", "--", *rels)
                except _queue().Superseded:
                    raise _Superseded from None
                published = True
                _update_state(commits=1)
                committed = True
    finally:
        if not published:
            _restore_paths(repo, rels_all)
    gone = not existed                             # gone before the gate: its removal is done, no record stays
    _record_held(rel_note, d_note, gone)           # (deleted meanwhile: the record stays so status sees the lag)
    _record_synced(rel_note, None if gone else digest)
    return Outcome(committed, d_note.reasons)


def _record_held(rel_note: str, decision: outbound.Decision, gone: bool = False) -> None:
    path = sync_dir() / "held.json"
    held = _read_json(path, {})
    if decision.allowed or gone:
        if held.pop(rel_note, None) is None:
            return
    else:
        if held.get(rel_note) == decision.reasons:
            return
        held[rel_note] = decision.reasons
    _write_state(path, json.dumps(held, sort_keys=True))


def _record_synced(rel_note: str, digest: str | None) -> None:
    path = sync_dir() / "synced.json"
    synced = _read_json(path, {})
    if digest is None:
        if synced.pop(rel_note, None) is None:
            return
    elif synced.get(rel_note) == digest:
        return
    else:
        synced[rel_note] = digest
    _write_state(path, json.dumps(synced, sort_keys=True))


def _attempt(
    repo: Path, kb: Path, note: Path, policy: Any, scan: Any, *, requeue: bool = True, require_armed: bool = False,
) -> Outcome | None:
    """One commit for one note; None when it could not be done (the note is queued or rotated back).

    Eligibility and the stamp are read together before the gate reads the note; just before anything is
    published the stamp is checked again, so a refusal that lands in between wins (skipped outcome)."""
    queue = _queue()
    try:
        stamp = queue.claim(note, require_armed)       # before the gate reads the note
    except Exception:  # noqa: BLE001  (the claim failed: schedule a retry like any failed commit)
        with contextlib.suppress(Exception):
            queue.enqueue(note, keep_suspended=True) if requeue else queue.rotate(note)
        return None
    if stamp is None:
        return Outcome(skipped=True)                   # suspended, or its marker is gone
    try:
        outcome = _commit_note(repo, kb, note, policy, scan, stamp)
    except _Superseded:
        return Outcome(skipped=True)
    except Exception:  # noqa: BLE001  (a failed commit must never block the write)
        with contextlib.suppress(Exception):
            queue.enqueue(note, keep_suspended=True) if requeue else queue.rotate(note)
        return None
    with contextlib.suppress(Exception):
        queue.forget(note, stamp)                      # only if nobody queued it again meanwhile
    return outcome


_last_refusal = ""


def _refuse(kind: str, note: Path | None = None) -> str:
    """Record that a write was not committed and why; the caller says so once. An already queued copy
    of the note is suspended, so no other writer's retry commits what this one was refused."""
    global _last_refusal
    _last_refusal = kind
    with contextlib.suppress(Exception):
        _queue().record_refusal(kind)
        if note is not None:
            _queue().suspend(note)
    return "refused"


def refusal_notice() -> str:
    """The sentence a writer prints (once) after commit_on_write returned "refused"."""
    return _queue().notice(_last_refusal or "config")


def commit_on_write(
    kb: Path, note: Path, *, policy: Any = None, scan: Any = None, from_queue: bool = False,
) -> str:
    """Gate a note that was just written and commit its shared copy. Never raises.

    Every decision input (the stored policy, the queue marker) is read inside the outbox lock, so a
    policy refresh or a refusal that lands meanwhile is never missed. from_queue is for a commit that
    was started because the note was queued: it commits only while the note's marker is still armed.

    Returns "off", "not-initialised", "other-kb", "outside", "refused", "skipped", "committed",
    "unchanged" or "queued".
    """
    ours = False
    try:
        if not enabled():
            return "off"
        repo = outbox_repo()
        if repo is None:
            return "not-initialised"
        kb, note = Path(kb), Path(note)
        if _real(kb) != bound_kb():
            return "other-kb"
        try:
            _rel(kb, note)
        except ValueError:
            return "outside"
        ours = True
        if policy is None and (kind := _refusal_without_lock()):
            return _refuse(kind, note)                 # needs no lock, so a busy lock cannot turn it into a marker
        with _locked(repo):
            try:
                if policy is None:
                    policy = outbound.load_stored_policy()
            except outbound.SyncSettingsRefused as exc:
                return _refuse(exc.kind, note)         # fail closed, and queue nothing new
            except (outbound.OutboundConfigError, ImportError):
                return _refuse("config", note)         # a damaged policy leaves no marker either
            outcome = _attempt(repo, kb, note, policy, scan, require_armed=from_queue)
            if outcome is None:
                return "queued"
            if outcome.skipped:
                return "skipped"                       # suspended or superseded since it was queued
            _retry_pending(repo, kb, note, policy, scan)
            return "committed" if outcome.committed else "unchanged"
    except Exception:  # noqa: BLE001
        if ours:
            with contextlib.suppress(Exception):
                if policy is None and (kind := _refusal_without_lock()):
                    return _refuse(kind, note)         # a refusal that arrived while it waited: no armed marker
                _queue().enqueue(note)
        return "queued"


def _refusal_without_lock() -> str | None:
    """The refusal class that can be decided from the config, the environment and the policy file alone."""
    try:
        refusal = plugin_module("reflect_config").sync_refusal()
        if refusal is not None:
            return refusal[0]
        _queue().read_policy()
    except ValueError:
        return "config"
    except Exception:  # noqa: BLE001  (an unreadable config is a refusal, not a reason to queue)
        return "config"
    return None


def _retry_pending(repo: Path, kb: Path, current: Path, policy: Any, scan: Any) -> None:
    """Retry the oldest queued notes of this KB. A failing one goes to the back and the rest still run."""
    eligible: list[Path] = []
    for note in _queue().pending():
        if Path(os.path.abspath(note)) == Path(os.path.abspath(current)):
            continue
        try:
            _rel(kb, note)
        except ValueError:
            continue                                   # not a note of the bound KB: not ours to retry
        eligible.append(note)
    for note in eligible[:RETRY_BATCH]:
        _attempt(repo, kb, note, policy, scan, requeue=False, require_armed=True)   # armed now, not when listed


def _walk_notes(kb: Path) -> tuple[list[Path], int]:
    """Every note of the KB, and how many folders could not be read (a missing documents/ counts)."""
    notes: list[Path] = []
    errors: list[OSError] = []
    for root, dirs, files in os.walk(Path(kb) / outbound.DOCUMENTS_DIR, followlinks=False, onerror=errors.append):
        dirs.sort()
        for name in sorted(files):
            path = Path(root) / name
            if outbound.classify(path.relative_to(kb).as_posix()) == "note":
                notes.append(path)
    return notes, len(errors)


def commit_existing(kb: Path, *, policy: Any = None, scan: Any = None) -> dict[str, Any]:
    """Gate and commit every note already in the KB (one commit each). Counts only."""
    repo = outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    kb = Path(kb)
    if _real(kb) != bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    with _locked(repo):
        return _reconcile(repo, kb, policy, scan)


def _reconcile(repo: Path, kb: Path, policy: Any, scan: Any) -> dict[str, Any]:
    """The body of commit_existing; the caller holds the outbox lock, so the policy is read under it."""
    if policy is None:
        policy = outbound.load_stored_policy()
    queue = _queue()
    gen = queue.refusal_gen()                          # a refusal that arrives during the run must survive it
    queue.rearm_all()                                  # a valid policy is in force: suspended entries may commit again
    notes, unreadable = _walk_notes(kb)
    committed = failed = held_notes = removed = 0
    held: Counter[str] = Counter()

    def gate_all(collect: Any) -> None:
        for n in notes:
            d_note = outbound.gate(n, kb, policy=policy, scan=collect)
            if _sidecar_of(n).is_file():
                outbound.gate(_sidecar_of(n), kb, policy=policy, scan=collect, _notes={n: d_note})

    scan = outbound.primed_scan(scan, gate_all)     # one scanner run for many notes; a note that changed meanwhile is scanned alone
    for note in notes:
        outcome = _attempt(repo, kb, note, policy, scan)
        if outcome is None:
            failed += 1
            continue
        committed += outcome.committed
        held_notes += bool(outcome.held)
        held.update(outcome.held)
    if not unreadable and not failed:              # only a complete walk proves a note is gone
        seen = {n.relative_to(kb).as_posix() for n in notes}
        failed_rels: set[str] = set()
        own = set(_read_json(sync_dir() / "synced.json", {}))      # notes this machine gated: only these can be "deleted here"
        for rel in sorted(_head_notes(repo) - seen):
            if os.path.lexists(kb / rel) or rel not in own:        # a note that came from another machine is not ours to remove
                continue
            outcome = _attempt(repo, kb, kb / rel, policy, scan)
            if outcome is None:
                failed += 1
                failed_rels.add(rel)               # its record must stay: the lag is still real
            else:
                removed += outcome.committed
        held_rec = _read_json(sync_dir() / "held.json", {})
        synced_rec = _read_json(sync_dir() / "synced.json", {})
        for rel in sorted((set(held_rec) | set(synced_rec)) - seen - failed_rels):   # records of gone notes
            if not os.path.lexists(kb / rel):
                _record_held(rel, outbound.Decision(False), True)
                _record_synced(rel, None)
        if not failed:
            with contextlib.suppress(Exception):
                queue.clear_refusal(gen)           # a full reconcile under a valid policy catches up
    return {"notes": len(notes), "committed": committed, "held_notes": held_notes, "removed": removed,
            "held_by_reason": dict(sorted(held.items())), "failed": failed + unreadable}


def _head_notes(repo: Path) -> set[str]:
    """The notes the last commit holds, with the note a lone sidecar belongs to."""
    names = git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", outbound.DOCUMENTS_DIR).stdout.split("\0")
    rels: set[str] = set()
    for rel in filter(None, names):
        kind = outbound.classify(rel)
        if kind == "note":
            rels.add(rel)
        elif kind == "sidecar":
            rels.add(rel[: -len(outbound.SIDECAR_SUFFIX)] + ".md")
    return rels


# ---------------------------------------------------------------------------
# status (counts only)
# ---------------------------------------------------------------------------


def _count(folder: Path, suffix: str) -> int:
    return sum(1 for p in folder.rglob("*") if p.name.casefold().endswith(suffix)) if folder.is_dir() else 0


def _stale(kb: Path | None) -> int | None:
    """Notes whose local bytes are not what was last gated (written outside a write path, or by
    migrate-ids), plus notes the outbox knows that are gone locally. sync init --commit-existing repairs."""
    if kb is None:
        return None
    notes, _ = _walk_notes(kb)
    synced = _read_json(sync_dir() / "synced.json", {})
    seen = {n.relative_to(kb).as_posix() for n in notes}
    return sum(1 for n in notes if synced.get(n.relative_to(kb).as_posix()) != _digest(n)) + len(set(synced) - seen)


def _current_policy() -> outbound.Policy | None:
    """What the user config says now, or None when it cannot be read (status never raises)."""
    try:
        return outbound.load_policy(user_only=True)
    except Exception:  # noqa: BLE001
        return None


def _held_counts() -> tuple[int, int, bool]:
    """(paths held back now, of those changed here since they were refused, whether the list is damaged)."""
    from reflect_kb import outbox_sync

    held, damaged = outbox_sync.held_list()
    return len(held), sum(1 for e in held.values() if e.get("diverged")), damaged


def _merge_stuck(repo: Path | None) -> bool:
    """Did a merge fail and then fail to clean up after itself (see outbox_merge)?"""
    return repo is not None and (sync_dir() / "merge-stuck").exists()


def policy_status() -> dict[str, Any]:
    """The stored policy's state without anything that reads the notes (sync check and sync policy use this)."""
    return _policy_status(outbox_repo())


def _policy_status(repo: Path | None) -> dict[str, Any]:
    """Counts only: is a policy stored, how many exclusions, and does the user config say something else."""
    if repo is None:
        return {"stored": False, "valid": False, "exclusions": 0, "drift": None}
    try:
        stored = _queue().read_policy()
    except ValueError:
        return {"stored": (sync_dir() / "policy.json").is_file(), "valid": False, "exclusions": 0, "drift": None}
    current = _current_policy()
    drift = None if current is None else outbound.policy_digest(current) != stored["hash"]
    return {"stored": True, "valid": True, "exclusions": len(stored["exclude_projects"]), "drift": drift}


def refresh_policy(kb: Path, *, scan: Any = None) -> dict[str, Any]:
    """Re-read the user-level sync settings into the stored policy, then reconcile under it.

    The write of policy.json is not a git commit. The reconcile is commit_existing: newly excluded
    notes leave HEAD, suspended queue entries are armed again, and a refusal is cleared."""
    repo = outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if _real(Path(kb)) != bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    with _locked(repo):                                # resolve, store and reconcile under one lock
        policy = outbound.load_policy(user_only=True)  # a read of the user config: nothing is stored on failure
        _store_policy(policy)
        try:
            return _reconcile(repo, Path(kb), None, scan)
        except Exception as exc:
            raise PolicyStoredError(str(exc)) from exc


def _store_policy(policy: outbound.Policy) -> None:
    cfg = plugin_module("reflect_config")
    sources = [str(path) for level, path, _ in cfg.layer_files() if level == "user" and path.is_file()]
    _queue().write_policy(sorted(policy.exclude_projects), policy.allow_without_gitleaks, sources)
    os.chmod(sync_dir() / "policy.json", 0o600)


def _signing_status() -> dict[str, Any]:
    """This machine's key fingerprint (public), read from files: status starts no process."""
    from reflect_kb import outbox_trust

    try:
        fingerprint = outbox_trust.own_fingerprint()
    except OutboxError:
        fingerprint = None
    return {"fingerprint": fingerprint, "host": _read_host_id()}


def _read_host_id() -> str | None:
    try:
        value = (sync_dir() / "host-id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if HOST_ID_RE.fullmatch(value) else None


def _trust_status() -> dict[str, Any]:
    from reflect_kb import outbox_trust

    try:
        data = outbox_trust.load_trust()
        damaged = False
    except OutboxError:
        data, damaged = {"confirmed": {}, "revoked": {}}, True
    return {"trusted": len(data["confirmed"]), "revoked": len(data["revoked"]), "damaged": damaged}


REFRESH = "then run reflect sync policy --refresh"
_FIXES = {
    "excluded_project": "it names a project in sync.exclude_projects and stays here on purpose; take the project off that list to share it",
    "visibility_local": "visibility: local keeps it here on purpose; remove that line to share it",
    "visibility_unknown": "set visibility to shared, or remove the key",
    "provenance_unsupported": "provenance must be a mapping (provenance: {source_path: ...}) or absent: rewrite it or remove it",
    "rewrite_unverified": "a path or id in the frontmatter could not be rewritten safely: check source_path, session_id and sources",
    "frontmatter_unparseable": "the frontmatter is not valid YAML: fix it",
    "frontmatter_unclosed": "the frontmatter has no closing ---: add it",
    "no_frontmatter": "the note has no frontmatter: add one",
    "duplicate_key": "a frontmatter key appears twice: keep one",
    "yaml_alias": "the frontmatter uses a YAML anchor or alias: write the value out",
    "yaml_unsupported": "the frontmatter uses a YAML form the gate does not read (a tag or a complex key): use plain values",
    "private_span_unclosed": "a <private> span has no closing tag: close it",
    "frontmatter_broken_by_strip": "a <private> span crosses the frontmatter: keep private spans in the body",
    "symlink": "the note is a link: put the file itself there",
    "no_scanner": "no secret scanner ran: install gitleaks",
}


def held_fix(reason: str) -> str:
    """How the owner can share a note held for this reason (one line; names no note)."""
    if reason.startswith("scan_error"):
        return f"the secret scanner failed on it: check that gitleaks runs, {REFRESH}"
    if reason.startswith("secret:"):
        return f"a secret was found: remove it from the note or put it in <private>...</private>, {REFRESH}"
    fix = _FIXES.get(reason)
    if fix is None:
        return f"fix what the reason names, {REFRESH}"
    return fix if reason in ("excluded_project", "visibility_local", "no_scanner") else f"{fix}, {REFRESH}"


def held_notes() -> list[tuple[str, list[str]]]:
    """(path in the KB, reasons) of every note of this machine that is held back. Local only: for the owner's terminal."""
    held = _read_json(sync_dir() / "held.json", {})
    return sorted((rel, list(reasons)) for rel, reasons in held.items() if isinstance(reasons, list))


def status() -> dict[str, Any]:
    """Counts only: no titles, no paths, no hold detail beyond the reason names."""
    repo = outbox_repo()
    held = _read_json(sync_dir() / "held.json", {})
    by_reason: Counter[str] = Counter(r for reasons in held.values() for r in reasons)
    state = _read_json(sync_dir() / "state.json", {})
    docs = repo / outbound.DOCUMENTS_DIR if repo else Path(os.devnull)
    queued = _queue().entries()
    return {
        "enabled": enabled(),
        "initialised": repo is not None,
        "shared": {"notes": _count(docs, ".md"), "sidecars": _count(docs, outbound.SIDECAR_SUFFIX)},
        "held": {"total": len(held), "by_reason": dict(sorted(by_reason.items()))},
        "refused": _queue().read_refusal(),
        "pending": sum(1 for e in queued if not e.suspended),
        "suspended": sum(1 for e in queued if e.suspended),
        "queue_corrupt": sum(1 for e in queued if e.note is None),
        "policy": _policy_status(repo),
        "signing": _signing_status(),
        "trust": _trust_status(),
        "stale": _stale(bound_kb()) if repo else None,
        "stale_lock": repo is not None and _stale_git_lock(repo),
        "merge_stuck": _merge_stuck(repo),
        "stale_locks_cleared": int(state.get("stale_locks_cleared", 0)),
        "commits": int(state.get("commits", 0)),
        "last_commit": state.get("last_commit"),
        "sync": {
            "syncs": int(state.get("syncs", 0)), "conflicts": int(state.get("conflicts", 0)),
            "false_conflicts": int(state.get("false_conflicts", 0)), "kept_edit": int(state.get("kept_edit", 0)),
            "dropped": _held_counts()[0], "diverged": _held_counts()[1], "held_list_damaged": _held_counts()[2],
            "last_sync": state.get("last_sync"),
            "hub": bool(_queue().read_config().get("hub")),
            "remote": bool(_queue().read_config().get("remote")), "push_refused": int(state.get("push_refused", 0)),
            "last_push": state.get("last_push"), "last_pull": state.get("last_pull"),
            "refused_by_reason": {k[len("refused_"):]: int(v) for k, v in sorted(state.items()) if k.startswith("refused_") and int(v)},
            "previous_hub": _previous_hub_status(),
        },
    }
