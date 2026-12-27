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

from reflect_kb import outbound, outbox, outbox_hosts, outbox_merge, outbox_remote, outbox_trust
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
    tip_host: str | None = None                # who wrote main's last commit (an id), when its key is known
    tip_fingerprint: str | None = None         # and the key that signed it (None: unsigned or not an ssh signature)
    unconfirmed: bool = False                  # this machine's key is not part of main yet: only its branch was pushed
    removed_before_push: int = 0               # files the pre-push check removed (a count; never named)
    already_on_hub: int = 0                    # of those, how many were pushed before: removing them here does not unshare them
    push_refused: int = 0                      # 1 when a secret stopped the push
    tip_reason: str = ""                       # why main's tip was refused (see outbox_trust.Tip.reason)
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


def _transfer(repo: Path, op: str, hub: Path | outbox_remote.Remote, *refspecs: str):
    """The one place that fetches or pushes. op is "fetch" or "push"; hub is an absolute local folder, or a Remote
    (outbox_remote: only the protocol of that remote is allowed, no redirect, no credential helper, no prompt, and for
    ssh only this machine's own key). For a local folder network protocols are off (only the file transport is allowed)
    and the hub's hooks do not run (the setting reaches the receiving process too). There is no force: a "+" refspec
    is refused, and so is anything that looks like an option."""
    if op not in ("fetch", "push") or any(r.startswith("-") or (op == "push" and r.startswith("+")) for r in refspecs):
        raise OutboxError("no forced push and no options in a refspec")
    if isinstance(hub, outbox_remote.Remote) and hub.network:
        extra, env = outbox_remote.transport(hub, outbox.signing_key())
        return outbox._run_git(repo, (op, "-q", hub.spec, *refspecs), check=False, env=env, extra=extra)
    if isinstance(hub, outbox_remote.Remote):
        hub = Path(hub.spec)
    if not hub.is_absolute() or not hub.is_dir():
        raise OutboxError("a transfer needs a local hub folder")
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
_NOT_PUT_BACK = frozenset({"path", "not_a_regular_file", "host_file", "host_removed"})


def _not_taken_path() -> Path:
    return outbox.sync_dir() / "not-taken.json"


class HeldListDamaged(OutboxError):
    """The list of held-back paths cannot be read: publishing without it could remove notes for everyone."""


def held_list() -> tuple[dict[str, dict], bool]:
    """(the held-back paths, whether the list is damaged). Each path maps to {reason, held (the blob this
    machine kept when it refused, or None), diverged}. A list that exists but is not a mapping of mappings, or
    that is missing although an earlier sync recorded one, is damaged: it is never read as "nothing held back"."""
    path = _not_taken_path()
    recorded = outbox._read_json(outbox.sync_dir() / "config.json", {}).get("not_taken_policy") is not None
    if not path.exists():
        return {}, recorded
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, True
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        return {}, True
    return data, False


def _load_held() -> dict[str, dict]:
    data, damaged = held_list()
    if damaged:
        raise HeldListDamaged("the held-back list is unreadable: nothing was published (see sync status)")
    return data


def _blobs(repo: Path, rev: str, paths: list[str]) -> dict[str, str]:
    if not paths:
        return {}
    out: dict[str, str] = {}
    for line in filter(None, git(repo, "ls-tree", "-r", "-z", rev, "--", *paths).stdout.split("\0")):
        meta, _, path = line.partition("\t")
        out[path] = meta.split()[2]
    return out


def hold_back_stricter(repo: Path, policy, scan) -> int:
    """After the policy got stricter: the notes that CAME FROM other machines (not ones this machine shared itself)
    that it no longer takes leave the host branch and go in the held-back list, so main keeps them. What this machine
    shared itself and now holds back is the owner taking it back: that removal travels, as before. The list is
    written before the commit. Returns how many paths were held back."""
    synced = outbox._read_json(outbox.sync_dir() / "synced.json", {})
    refuse: dict[str, str] = {}
    for rel in sorted(r for r in outbox._head_notes(repo) if r not in synced):
        side = rel[: -len(".md")] + outbound.SIDECAR_SUFFIX
        has_side = bool(_blobs(repo, "HEAD", [side]))
        if reason := outbox_merge._why_not(repo, "M", "100644", rel, policy, scan):
            refuse[rel] = reason
            if has_side:
                refuse[side] = "note_held"
        elif has_side and (reason := outbox_merge._why_not(repo, "M", "100644", side, policy, scan)):
            refuse[side] = reason
    refuse = {p: r for p, r in refuse.items() if _blobs(repo, "HEAD", [p])}
    if not refuse:
        return 0
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    held = _load_held()
    blobs = _blobs(repo, "HEAD", sorted(refuse))
    outbox._write_state(_not_taken_path(), json.dumps(
        {**held, **{p: {"reason": r, "held": blobs.get(p), "diverged": False} for p, r in refuse.items() if p not in held}},
        sort_keys=True))
    try:
        for path in sorted(refuse):
            git(repo, "rm", "-q", "-f", "--", path)
        git(repo, "commit", "-q", "-m", "sync: hold back paths this machine no longer takes")
    except BaseException:
        outbox_merge._restore(repo, old)
        raise
    return len(refuse)


def trust_machine(kb: Path, host: str, typed: str) -> None:
    """The owner pins a machine's key (see outbox_trust.confirm_host). No network."""
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if outbox._real(Path(kb)) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    with outbox._locked(repo):
        if not outbox_merge.recover(repo):
            raise OutboxError("a failed merge could not be cleaned up: see sync status")
        outbox_hosts.confirm_host(repo, host, typed)


def rekey_machine(kb: Path) -> tuple[str, str, str]:
    """A new id and key for this machine (see outbox_hosts.rekey). Returns (old id, new id, new fingerprint)."""
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if outbox._real(Path(kb)) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    with outbox._locked(repo):
        if not outbox_merge.recover(repo):
            raise OutboxError("a failed merge could not be cleaned up: see sync status")
        return outbox_hosts.rekey(repo)


def revoke_machine(kb: Path, host: str, *, drop_notes: bool, anyway: bool = False) -> outbox_hosts.Revoked:
    """Stop trusting a machine here; with drop_notes remove what it added. Returns what was done."""
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if outbox._real(Path(kb)) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    with outbox._locked(repo):
        if not outbox_merge.recover(repo):
            raise OutboxError("a failed merge could not be cleaned up: see sync status")
        return outbox_hosts.revoke_host(repo, host, drop_notes=drop_notes, anyway=anyway)


def _retake_if_policy_changed(repo: Path, policy, scan) -> None:
    """A merge only ever looks at what changed since the last one, so a path dropped under an old policy would
    stay dropped for good. When the stored policy differs from the one the held-back paths were judged under,
    look at them again."""
    config = outbox._read_json(outbox.sync_dir() / "config.json", {})
    current = outbox._queue().read_policy()["hash"]
    held = _load_held()
    if config.get("not_taken_policy") not in (None, current):
        if held:
            outbox_merge.retake(repo, "refs/sync/main", sorted(held), policy, scan)
        hold_back_stricter(repo, policy, scan)
    if config.get("not_taken_policy") != current:
        if not _not_taken_path().exists():
            outbox._write_state(_not_taken_path(), "{}")           # from now on a missing list means damage
        config["not_taken_policy"] = current
        outbox._write_state(outbox.sync_dir() / "config.json", json.dumps(config))


def _publish_commit(repo: Path, has_main: bool) -> str | None:
    """What to push as main: "HEAD" (the host branch, which contains main) when this machine holds nothing back,
    else a commit of the host tree with every path this machine did not take put back as the hub's main has it
    (parents: the hub's main and the host branch), so a local "no" changes only this machine's view. None when
    that tree is what main already is. A path is held back for as long as the host copy differs from the hub's
    (so a refused edit of a note this machine holds an older copy of keeps the hub's text on main); it is
    forgotten when main no longer has it (someone really removed it) or the host copy is now the hub's. The list
    must be readable: an unreadable one stops the sync (HeldListDamaged)."""
    held = _load_held()
    if not has_main or not held:
        return "HEAD"
    paths = sorted(held)
    entries = _blobs(repo, "refs/sync/main", paths)
    modes: dict[str, str] = {}
    for line in filter(None, git(repo, "ls-tree", "-r", "-z", "refs/sync/main", "--", *paths).stdout.split("\0")):
        meta, _, path = line.partition("\t")
        modes[path] = meta.split()[0]
    on_host = _blobs(repo, "HEAD", paths)
    keep: dict[str, dict] = {}
    for path, entry in held.items():
        if path not in entries or on_host.get(path) == entries[path]:
            continue
        # what main has NOW decides, not the reason stored earlier: a link, a special file or an unsafe name is
        # never put back (the one removal a machine may make for all)
        if modes.get(path) not in ("100644", "100755") or outbox_merge._unsafe_name(path):
            continue
        # the copy this machine holds is not what it refused: someone here changed it since (both sides changed it)
        keep[path] = {**entry, "diverged": on_host.get(path) != entry.get("held")}
    notes_here = _blobs(repo, "HEAD", [p[: -len(outbound.SIDECAR_SUFFIX)] + ".md" for p in keep if p.endswith(outbound.SIDECAR_SUFFIX)])
    keep = {p: e for p, e in keep.items()                      # a sidecar without its note is not put back
            if not p.endswith(outbound.SIDECAR_SUFFIX) or (p[: -len(outbound.SIDECAR_SUFFIX)] + ".md") in notes_here
            or (p[: -len(outbound.SIDECAR_SUFFIX)] + ".md") in keep}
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
            git(repo, "update-index", "--add", "--cacheinfo", modes[path], entries[path], path, env=env)
        tree = git(repo, "write-tree", env=env).stdout.strip()
    finally:
        index.unlink(missing_ok=True)
    if (tree == git(repo, "rev-parse", "refs/sync/main^{tree}").stdout.strip()
            and not git(repo, "rev-list", "--no-merges", "-n", "1", "HEAD", "^refs/sync/main").stdout.strip()):
        return None                                       # the same tree and no commit of ours main lacks (a confirmation is one)
    return git(repo, "commit-tree", "-S", tree, "-p", "refs/sync/main", "-p", "HEAD", "-m", "sync: publish").stdout.strip()


def _remember(repo: Path, result: SyncResult):
    """The merge's before_commit hook: what this machine does not take is written to the held list before the merge is
    committed (a stop after the commit must find it written), so main keeps it and a local "no" removes nothing for all."""
    def remember(dropped_paths, old):
        held = _load_held()
        new = sorted(p for p, r in dropped_paths.items() if r not in _NOT_PUT_BACK and p not in held)
        if new:
            kept = _blobs(repo, old, new)                          # the copy this machine holds when it refuses
            outbox._write_state(_not_taken_path(), json.dumps(
                {**held, **{p: {"reason": dropped_paths[p], "held": kept.get(p), "diverged": False} for p in new}}, sort_keys=True))
        result.dropped += len(new)
    return remember


def _catch_up_own_branch(repo: Path, branch: str, policy, scan, result: SyncResult) -> bool:
    """A machine restored from a backup is behind its own branch on the hub. When that copy is ahead and its tip is
    signed by this machine's own key, merge it first, so the push of the branch is a fast-forward again."""
    ref = f"{outbox_trust.HOST_REFS}/{branch[len(outbox.BRANCH_PREFIX):]}"
    if not outbox_trust._exists(repo, ref):
        return True
    if git(repo, "merge-base", "--is-ancestor", ref, "HEAD", check=False).returncode == 0:
        return True
    tip = git(repo, "rev-parse", f"{ref}^{{commit}}").stdout.strip()
    if not outbox_trust.own_commit_signed(repo, tip):
        return True                                        # not ours: never merged here (the push will say so)
    return outbox_merge.merge_ref(repo, ref, policy=policy, scan=scan, before_commit=_remember(repo, result)).ok


def _regated_path() -> Path:
    return outbox.sync_dir() / "regated.json"


def _judge_blobs(repo: Path, todo: dict[str, str], policy, scan) -> dict[str, str]:
    """blob -> reason for the blobs (blob -> path) that the stored policy holds. A note is judged as a note, a record as a
    record; a sidecar only for secrets (it is held with its note, which the tree check judges). The text is put in a
    scratch folder at its own relative path, so the folder rules of the gate see the path it would have."""
    texts = outbox.cat_blobs(repo, list(todo))
    scratch = outbox._private_dir(outbox.sync_dir() / "regate-scratch")
    held: dict[str, str] = {}
    for blob, path in todo.items():
        raw = texts.get(blob)
        if raw is None:
            held[blob] = "unreadable"
            continue
        target = scratch / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        try:
            if outbound.classify(path) == "sidecar":
                hits = outbound.secret_reasons([raw.decode("utf-8", "replace")], scan, allow_without_scanner=policy.allow_without_gitleaks)
                reason = hits[0] if hits else None
            elif outbox_merge._is_record(path):
                reason = outbox_merge._record_reason(raw.decode("utf-8", "replace"), policy, scan)
            else:
                reason = outbox_merge._why_not(scratch, "M", "100644", path, policy, scan)
        finally:
            target.unlink(missing_ok=True)
        if reason:
            held[blob] = reason
    return held


def _replace_unpushed(repo: Path, held: dict[str, str], tree: dict[str, tuple[str, str]], pushed: list[str]) -> None:
    """The commits that were never pushed held a file the gate holds: replace them by ONE signed commit with the same
    tree minus what is held. Its parents are what already left (this machine's branch on the hub, the hub's main), so
    nothing that was pushed is rewritten and no force is needed. Sync-Confirm and Sync-Revoke lines are carried over."""
    gone = {p for p, (_m, b) in tree.items() if b in held}
    gone |= {p[: -len(".md")] + outbound.SIDECAR_SUFFIX for p in gone if p.endswith(".md")}
    scratch_index = outbox.sync_dir() / "replace.index"
    env = {"GIT_INDEX_FILE": str(scratch_index)}
    try:
        git(repo, "read-tree", "HEAD", env=env)
        listed = set(git(repo, "ls-files", "-z", env=env).stdout.split("\0"))
        for path in sorted(gone & listed):
            git(repo, "update-index", "--force-remove", "--", path, env=env)
        new_tree = git(repo, "write-tree", env=env).stdout.strip()
    finally:
        scratch_index.unlink(missing_ok=True)
    replaced = outbox_trust._rev_list(repo, ["HEAD", *[f"^{t}" for t in pushed]])
    lines: list[str] = []
    for sha in replaced:
        message = git(repo, "cat-file", "commit", sha).stdout.partition("\n\n")[2]
        lines += [x for x in message.rstrip("\n").rsplit("\n\n", 1)[-1].split("\n") if outbox_trust._TRAILER.fullmatch(x)]
    parents = [t for t in pushed] or [git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.split()[0]]
    args = ["commit-tree", "-S", new_tree, *[x for p in parents for x in ("-p", p)], "-m", "sync: replace commits that held a file the gate holds"]
    if lines:
        args += ["-m", "\n".join(dict.fromkeys(lines))]
    sha = git(repo, *args).stdout.strip()
    branch = git(repo, "symbolic-ref", "HEAD").stdout.strip()
    git(repo, "update-ref", branch, sha)
    git(repo, "reset", "-q", "--hard", "HEAD")
    outbox._update_state(commits=1)


def _regate_before_push(repo: Path, policy, scan, result: SyncResult) -> bool:
    """The check at the boundary: everything this push would send is judged by the stored policy first, not only the newest
    files. (1) every note, sidecar and record in the commits that were never pushed (HEAD without this machine's branch on
    the hub and without the hub's main); if one is held, those commits are replaced by one clean commit (_replace_unpushed).
    (2) every file in HEAD: a file this machine shared itself that is held now is removed in a signed commit; one that came
    from another machine goes to the held-back list (main keeps it). A secret stops the push (push_refused) and the next
    sync sends the clean commit. A held file that is already on the hub is said so: removing it here does not unshare it.
    Blobs already judged under this policy, and the files the merge took from main, are not judged again."""
    policy_hash = outbox._queue().read_policy()["hash"]
    cache = outbox._read_json(_regated_path(), {})
    judged = set(cache.get("ok", [])) if cache.get("policy") == policy_hash else set()
    pushed = [r for r in (f"{outbox_trust.HOST_REFS}/{outbox.host_id()}", "refs/sync/main") if outbox_trust._exists(repo, r)]
    new_blobs: dict[str, str] = {}
    listing = git(repo, "rev-list", "--objects", "HEAD", *[f"^{t}" for t in pushed]).stdout.split("\n")
    for entry in listing:
        sha, _, path = entry.partition(" ")
        if path and sha not in judged and (outbound.classify(path) in ("note", "sidecar") or outbox_merge._is_record(path)):
            new_blobs[sha] = path
    tree = _regate_tree(repo)
    held_new = _judge_blobs(repo, new_blobs, policy, scan) if new_blobs else {}
    judged |= {b for b in new_blobs if b not in held_new}
    secret = any(r.startswith("secret") for r in held_new.values())
    if held_new:
        _replace_unpushed(repo, held_new, tree, pushed)
        result.removed_before_push += len(held_new)
        tree = _regate_tree(repo)
    own = set(outbox._read_json(outbox.sync_dir() / "synced.json", {}))
    own |= {p[: -len(".md")] + outbound.SIDECAR_SUFFIX for p in own}
    if outbox_trust._exists(repo, "refs/sync/main"):
        main_tree = _regate_tree(repo, "refs/sync/main")
        judged |= {b for p, (_m, b) in tree.items()                       # the merge that took it judged it (not what this machine shared)
                   if p not in own and main_tree.get(p, ("", ""))[1] == b}
    bad: dict[str, str] = {}
    for path, (mode, blob) in tree.items():
        if blob in judged:
            continue
        if outbox_merge._is_record(path):
            text, _why = outbound.read_capped(repo / path)
            reason = outbox_merge._record_reason(text or "", policy, scan) if text is not None else "unreadable"
        else:
            reason = outbox_merge._why_not(repo, "M", mode, path, policy, scan)
        if reason:
            bad[path] = reason
        else:
            judged.add(blob)
    outbox._write_state(_regated_path(), json.dumps({"policy": policy_hash, "ok": sorted(judged)}))
    if bad:
        mine = sorted(p for p in bad if p in own or outbox_merge._is_record(p))
        on_hub = _published_blobs(repo, pushed)
        result.already_on_hub += sum(1 for p in bad if tree[p][1] in on_hub)
        if mine:
            git(repo, "rm", "-q", "-f", "--", *mine)
            git(repo, "commit", "-q", "-m", "sync: remove what the gate holds before a push")
            outbox._update_state(commits=1)
        if any(p not in own and not outbox_merge._is_record(p) for p in bad):
            hold_back_stricter(repo, policy, scan)
        secret = secret or any(r.startswith("secret") for r in bad.values())
        result.removed_before_push += len(bad)
    if secret:
        outbox._update_state(push_refused=1)
        result.push_refused += 1
    return not secret


def _regate_tree(repo: Path, rev: str = "HEAD") -> dict[str, tuple[str, str]]:
    tree: dict[str, tuple[str, str]] = {}
    for line in filter(None, git(repo, "ls-tree", "-r", "-z", rev, "--", "documents", "conflicts").stdout.split("\0")):
        meta, _, path = line.partition("\t")
        mode, _kind, blob = meta.split()
        tree[path] = (mode, blob)
    return tree


def _published_blobs(repo: Path, pushed: list[str]) -> set[str]:
    if not pushed:
        return set()
    return {e.partition(" ")[0] for e in git(repo, "rev-list", "--objects", *pushed).stdout.split("\n") if e}


def _fail(result: SyncResult, reason: str) -> SyncResult:
    result.ok, result.reason = False, reason
    return result


def sync_now(kb: Path, hub_spec: str | os.PathLike[str] | None = None, *, scan=None, policy=None) -> SyncResult:
    """Merge the hub's main into this machine's host branch, then publish. Counts only; see the module doc."""
    cfg = outbox._queue().read_config()
    spec = hub_spec if hub_spec is not None else cfg.get("hub")
    if not spec:
        raise OutboxError("no hub given: run sync now --hub <folder> once (a stored remote is not used yet: syncing with it comes in a later part)")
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
        try:
            _load_held()
        except HeldListDamaged:
            return _fail(result, "held_list")
        if outbox.signing_key() is None:
            raise OutboxError("this outbox has no signing key: run reflect sync init")      # before anything is fetched
        outbox_trust.load_trust()                          # a missing or damaged trust list stops here
        branch = f"{outbox.BRANCH_PREFIX}{outbox.host_id()}"
        result.old_head = outbox.git(repo, "rev-parse", "HEAD").stdout.strip()
        for attempt in range(RETRIES + 1):
            has_main = _hub_has_main(hub)
            member = True                                  # may this machine write main? (not while main is judged below)
            if has_main and _transfer(repo, "fetch", hub, "+refs/heads/main:refs/sync/main").returncode != 0:
                return _fail(result, "fetch")
            if _transfer(repo, "fetch", hub, f"+refs/heads/host/*:{outbox_trust.HOST_REFS}/*").returncode != 0:
                return _fail(result, "fetch")              # the other machines' host files, as data only: never merged
            if not has_main and outbox_trust.accepted_main() is not None:
                # a machine that accepted a main before does not take a missing one for "first machine": it is a rewrite
                if _transfer(repo, "push", hub, f"{branch}:refs/heads/{branch}").returncode != 0:
                    return _fail(result, "push")
                result.tip_reason = "rewrite"
                return _fail(result, "untrusted_tip")
            if not outbox_merge.recover(repo):                     # a crashed run's merge or stuck mark goes first
                return _fail(result, "cleanup")
            if not _catch_up_own_branch(repo, branch, policy, scan, result):
                return _fail(result, "error")
            if has_main:
                tip = outbox_trust.judge_tip(repo, "refs/sync/main")
                result.tip_host, result.tip_fingerprint, result.tip_reason = tip.host, tip.fingerprint, tip.reason
                if not tip.trusted:                        # take nothing, publish nothing to main; the own branch may go
                    if _transfer(repo, "push", hub, f"{branch}:refs/heads/{branch}").returncode != 0:
                        return _fail(result, "push")
                    return _fail(result, "untrusted_tip")
                member = tip.member
                accepted = outbox_trust.accepted_main()
                if tip.nothing_new and accepted and accepted != tip.sha:
                    git(repo, "update-ref", "refs/sync/main", accepted)   # the hub's main is behind: work from the accepted one
                _retake_if_policy_changed(repo, policy, scan)

                merged = outbox_merge.merge_ref(repo, "refs/sync/main", policy=policy, scan=scan,
                                              before_commit=_remember(repo, result))
                if not merged.ok:
                    return _fail(result, merged.reason or "error")
                result.conflicts += merged.conflicts
                result.false_conflicts += merged.false_conflicts
                result.kept_edit += merged.kept_edit
                outbox_trust.advance_accepted(repo, tip.sha)       # main moves forward from here
            if not _regate_before_push(repo, policy, scan, result):
                return _fail(result, "push_refused")      # a secret was about to leave: nothing was pushed
            publish = _publish_commit(repo, has_main) if member else None
            if _transfer(repo, "push", hub, f"{branch}:refs/heads/{branch}").returncode != 0:
                return _fail(result, "push")
            if not member:                                 # its key is not part of main yet: only the branch goes
                result.unconfirmed = True
                break
            sha = git(repo, "rev-parse", publish or "HEAD").stdout.strip()
            if publish is not None and not outbox_trust.own_commit_signed(repo, sha):
                return _fail(result, "unsigned_tip")       # a commit the receivers would refuse is never pushed to main
            if publish is None or _transfer(repo, "push", hub, f"{publish}:refs/heads/main").returncode == 0:
                if publish is not None:
                    outbox_trust.advance_accepted(repo, sha)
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
        result.not_taken = len(held_list()[0])
        outbox._update_state(syncs=1, conflicts=result.conflicts, false_conflicts=result.false_conflicts,
                             kept_edit=result.kept_edit)
        config = outbox._read_json(outbox.sync_dir() / "config.json", {})
        if config.get("hub") != str(hub):
            config["hub"] = str(hub)
            outbox._write_state(outbox.sync_dir() / "config.json", json.dumps(config))
    return result
