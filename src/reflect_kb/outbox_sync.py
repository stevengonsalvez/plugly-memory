"""sync now (slice 3b, part 2a): meet the other machines through a hub, local only.

The hub is a bare git repo in a LOCAL folder (a local path or a file:// URL): the stand-in for the
KB remote of a later slice. sync now merges the hub's main into this machine's host branch with the
merge driver, then publishes: the host branch, and main (a fast-forward, because the host branch now
contains main; if main moved meanwhile, merge again and retry, a few times at most).

There is no network code path. A hub that is not a local folder is refused before anything runs
(exit 2, "remote sync arrives in slice 4"). The only two git commands that move objects between
repos, fetch and push, run in _transfer and nowhere else: on an absolute local path, with every
network protocol switched off, without the hub's hooks, and never with force.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from reflect_kb import outbound, outbox, outbox_merge
from reflect_kb.outbox import OutboxError, RemoteRefused, git

RETRIES = 3                                   # how often main may move under us before we give up (busy)
REFUSAL = "remote sync arrives in slice 4: only a local folder is accepted as the hub"
_URLISH = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://|^[^/\\\s]+@[^/\\\s]+:|^[A-Za-z0-9.\-]{2,}:[^/\\]|::")


@dataclass
class SyncResult:
    ok: bool
    reason: str | None = None                  # "unresolved", "cleanup", "error", "fetch", "push" or "busy"
    pushed: bool = False
    retries: int = 0
    conflicts: int = 0
    false_conflicts: int = 0
    kept_edit: int = 0
    dropped: int = 0                           # paths newly not taken by this sync (see not_taken for the total)
    not_taken: int = 0                         # paths this machine holds back now
    old_head: str = ""
    new_head: str = ""
    changes: list[tuple[str, str]] = field(default_factory=list)   # (git status letter, path) the merge brought in


def parse_hub(spec: str | os.PathLike[str]) -> Path:
    """The hub folder named by spec: a local path or a file:// URL. Anything else is refused, and nothing
    has run by then."""
    text = os.fspath(spec).strip()
    if text.lower().startswith("file://"):
        url = urlparse(text)
        if url.netloc not in ("", "localhost") or url.query or url.fragment:
            raise RemoteRefused(REFUSAL)
        text = unquote(url.path)
    elif _URLISH.search(text) and not re.match(r"^[A-Za-z]:[\\/]", text):
        raise RemoteRefused(REFUSAL)
    if not text:
        raise OutboxError("no hub given")
    return Path(os.path.abspath(Path(text).expanduser()))


def _prepare_hub(hub: Path, kb: Path, repo: Path) -> None:
    """The hub must be a bare repo, or a missing or empty folder that becomes one; never the KB or the outbox."""
    real = Path(os.path.realpath(hub))
    for other in (Path(os.path.realpath(kb)), Path(os.path.realpath(repo))):
        if outbox._inside(real, other) or outbox._inside(other, real):
            raise OutboxError("the hub must be a folder of its own, outside the KB and the outbox")
    if hub.exists():
        if not hub.is_dir():
            raise OutboxError("the hub is not a folder")
        if (hub / "HEAD").is_file() and (hub / "objects").is_dir():
            if git(hub, "rev-parse", "--is-bare-repository", check=False).stdout.strip() != "true":
                raise OutboxError("the hub is a working repository, not a bare one")
            return
        if any(hub.iterdir()):
            raise OutboxError("the hub folder is not empty and is not a bare git repository")
    outbox._private_dir(hub)
    git(hub, "init", "-q", "--bare", "--initial-branch=main", "--template=")


def _hub_has_main(hub: Path) -> bool:
    return git(hub, "rev-parse", "-q", "--verify", "refs/heads/main", check=False).returncode == 0


def _transfer(repo: Path, op: str, hub: Path, *refspecs: str):
    """The one place that fetches or pushes. op is "fetch" or "push"; hub is an absolute local folder.
    Network protocols are off (only the file transport is allowed), the hub's hooks do not run (the
    setting reaches the receiving process too), and there is no force: a "+" refspec is refused."""
    if op not in ("fetch", "push") or not hub.is_absolute() or not hub.is_dir():
        raise OutboxError("a transfer needs a local hub folder")
    if any(r.startswith("+") for r in refspecs if op == "push"):
        raise OutboxError("no forced push")
    binary = shutil.which("git")
    if binary is None:
        raise OutboxError("git is not installed")
    # The local transport drops -c settings before it starts the other side, so the hub's hooks are switched
    # off in the command that is started there. (git reads a pack-objects hook only from protected config,
    # never from the hub's own, which a test checks.)
    side = "receive-pack" if op == "push" else "upload-pack"
    command = f"{shlex.quote(binary)} -c core.hooksPath={os.devnull} {side}"
    extra = ("-c", "protocol.allow=never", "-c", "protocol.file.allow=always")
    args = (op, "-q", f"--{side}={command}", str(hub), *refspecs)
    return outbox._run_git(repo, args, check=False, env={"GIT_ALLOW_PROTOCOL": "file"}, extra=extra)


# Dropped for these reasons, a path is not put back on main: they are the one removal a machine may make for
# all (a path that is not a note, sidecar or record, a link or a special file, an unsafe name).
_NOT_PUT_BACK = frozenset({"path", "not_a_regular_file"})


def _not_taken_path() -> Path:
    return outbox.sync_dir() / "not-taken.json"


def _retake_if_policy_changed(repo: Path, policy, scan) -> None:
    """A merge only ever looks at what changed since the last one, so a path dropped under an old policy would
    stay dropped for good. When the stored policy differs from the one the held-back paths were judged under,
    look at them again."""
    config = outbox._read_json(outbox.sync_dir() / "config.json", {})
    current = outbox._queue().read_policy()["hash"]
    held = outbox._read_json(_not_taken_path(), {})
    if held and config.get("not_taken_policy") not in (None, current):
        outbox_merge.retake(repo, "refs/sync/main", sorted(held), policy, scan)
    if config.get("not_taken_policy") != current:
        config["not_taken_policy"] = current
        outbox._write_state(outbox.sync_dir() / "config.json", json.dumps(config))


def _publish_commit(repo: Path, has_main: bool) -> str | None:
    """What to push as main: "HEAD" (the host branch, which contains main) when this machine holds nothing back,
    else a commit of the host tree with every path this machine did not take put back as the hub's main has it
    (parents: the hub's main and the host branch), so a local "no" changes only this machine's view. None when
    that tree is what main already is. Paths main no longer has (someone really removed them) or that the host
    branch now holds are forgotten."""
    held = outbox._read_json(_not_taken_path(), {})
    if not has_main or not held:
        return "HEAD"
    paths = sorted(held)
    entries: dict[str, tuple[str, str]] = {}
    listing = git(repo, "ls-tree", "-r", "-z", "refs/sync/main", "--", *paths).stdout.split("\0")
    for line in filter(None, listing):
        meta, _, path = line.partition("\t")
        mode, _kind, sha = meta.split()
        entries[path] = (mode, sha)
    on_host = set(git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *paths).stdout.split("\0")) - {""}
    keep = {p: r for p, r in held.items() if p in entries and p not in on_host}
    if keep != held:
        outbox._write_state(_not_taken_path(), json.dumps(keep, sort_keys=True))
    if not keep:
        return "HEAD"
    index = outbox.sync_dir() / "publish.index"
    index.unlink(missing_ok=True)
    env = {"GIT_INDEX_FILE": str(index)}
    try:
        git(repo, "read-tree", "HEAD", env=env)
        for path in sorted(keep):
            mode, sha = entries[path]
            git(repo, "update-index", "--add", "--cacheinfo", mode, sha, path, env=env)
        tree = git(repo, "write-tree", env=env).stdout.strip()
    finally:
        index.unlink(missing_ok=True)
    if tree == git(repo, "rev-parse", "refs/sync/main^{tree}").stdout.strip():
        return None
    return git(repo, "commit-tree", tree, "-p", "refs/sync/main", "-p", "HEAD", "-m", "sync: publish").stdout.strip()


def _fail(result: SyncResult, reason: str) -> SyncResult:
    result.ok, result.reason = False, reason
    return result


def sync_now(kb: Path, hub_spec: str | os.PathLike[str] | None = None, *, scan=None, policy=None) -> SyncResult:
    """Merge the hub's main into this machine's host branch, then publish. Counts only; see the module doc."""
    cfg = outbox._queue().read_config()
    spec = hub_spec if hub_spec is not None else cfg.get("hub")
    if not spec:
        raise OutboxError("no hub given: run sync now --hub <folder> once")
    hub = parse_hub(spec)                                  # refuses a URL before anything else runs
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    kb = Path(kb)
    if outbox._real(kb) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    result = SyncResult(True)
    with outbox._locked(repo):
        if policy is None:
            policy = outbound.load_stored_policy()         # read under the lock, like every commit path
        _prepare_hub(hub, kb, repo)
        branch = f"{outbox.BRANCH_PREFIX}{outbox.host_id()}"
        result.old_head = outbox.git(repo, "rev-parse", "HEAD").stdout.strip()
        for attempt in range(RETRIES + 1):
            if _hub_has_main(hub):
                if _transfer(repo, "fetch", hub, "+refs/heads/main:refs/sync/main").returncode != 0:
                    return _fail(result, "fetch")
                _retake_if_policy_changed(repo, policy, scan)
                merged = outbox_merge.merge_ref(repo, "refs/sync/main", policy=policy, scan=scan)
                if not merged.ok:
                    return _fail(result, merged.reason or "error")
                result.conflicts += merged.conflicts
                result.false_conflicts += merged.false_conflicts
                result.kept_edit += merged.kept_edit
                held = outbox._read_json(_not_taken_path(), {})
                fresh = {p: r for p, r in merged.dropped_paths.items() if r not in _NOT_PUT_BACK and p not in held}
                result.dropped += len(fresh)
                if fresh:
                    outbox._write_state(_not_taken_path(), json.dumps({**held, **fresh}, sort_keys=True))
            publish = _publish_commit(repo, _hub_has_main(hub))
            if _transfer(repo, "push", hub, f"{branch}:refs/heads/{branch}").returncode != 0:
                return _fail(result, "push")
            if publish is None or _transfer(repo, "push", hub, f"{publish}:refs/heads/main").returncode == 0:
                result.pushed = True
                break
            result.retries += 1                            # main moved: merge it in and try again
        else:
            return _fail(result, "busy")
        result.new_head = git(repo, "rev-parse", "HEAD").stdout.strip()
        if result.new_head != result.old_head:
            raw = git(repo, "diff", "--name-status", "-z", "--no-renames", result.old_head, result.new_head).stdout.split("\0")
            it = iter(filter(None, raw))
            result.changes = [(s, next(it, "")) for s in it]
        result.not_taken = len(outbox._read_json(_not_taken_path(), {}))
        outbox._update_state(syncs=1, conflicts=result.conflicts, false_conflicts=result.false_conflicts,
                             kept_edit=result.kept_edit)
        config = outbox._read_json(outbox.sync_dir() / "config.json", {})
        if config.get("hub") != str(hub):
            config["hub"] = str(hub)
            outbox._write_state(outbox.sync_dir() / "config.json", json.dumps(config))
    return result
