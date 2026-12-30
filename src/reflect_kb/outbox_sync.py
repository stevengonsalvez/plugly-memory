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
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

import yaml

from reflect_kb import outbound, outbox, outbox_hosts, outbox_merge, outbox_remote, outbox_trust
from reflect_kb.outbox import OutboxError, RemoteRefused, git

RETRIES = 3                                   # how often main may move under us before we give up (busy)
REFUSAL = "remote sync arrives in slice 4: only a local folder is accepted as the hub"
_URLISH = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://|^[^/\\\s]+@[^/\\\s]+:|^[A-Za-z0-9.\-]{2,}:[^/\\]|::")


@dataclass
class SyncResult:
    ok: bool
    source: str = ""                           # "folder" or "remote": which one this run used (never the address)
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
    removed_before_push: int = 0               # files the check before a push took out of the commits to send (a count; never named)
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


PUSHED_REFS = outbox_trust.PUSHED_REFS
QUARANTINE = "refs/sync/quarantine/main"          # what the hub's main is fetched into; refs/sync/main is only what was accepted
FETCH_TIMEOUT_S = 300.0                           # one transfer may not take longer: the sync stops and the local KB goes on
MAX_RANGE_COMMITS = 50_000                        # more new commits than this in one pull: refused
MAX_RANGE_BYTES = 1 << 30                         # more new data than this (on disk, compressed) in one pull: refused


def no_answer(done, hub=None) -> str:
    """Why the hub did not answer, read from git's error text. The text itself is never repeated: it can hold the address.
    hub (a Remote or a folder) says which advice fits: only an ssh remote uses this machine's key."""
    err = (done.stderr if isinstance(done.stderr, str) else "").lower()
    kind = hub.kind if isinstance(hub, outbox_remote.Remote) else "file"
    if "host key verification failed" in err or "host key is known" in err or "remote host identification has changed" in err:
        return ("the remote's ssh host key is not known on this machine (or it changed): compare it with the key its provider "
                "publishes, add it to ~/.ssh/known_hosts, then run again. Nothing was changed")
    key = outbox.signing_key()
    where = f" ({key.with_name(key.name + '.pub')})" if key is not None else ""
    if kind == "ssh" and "permission denied (publickey" in err:
        return ("the remote refused this machine's key: add this machine's public key" + where + " to the repository as a "
                "deploy key with write access, then run again. Nothing was changed")
    if kind == "ssh" and "repository not found" in err:     # a wrong address, or a key that is not this repository's
        return ("the remote found no repository at that address for this machine's key: check the address, and that the "
                "public key" + where + " is a deploy key of that repository, then run again. Nothing was changed")
    if kind == "https" and "repository not found" in err:   # a wrong address, or a private repository without a sign-in
        return ("the https remote found no repository at that address: check it. For a private repository use its ssh address "
                "(git@host:owner/repo.git) instead, because sync uses no stored credentials. Nothing was changed")
    if kind == "https" and ("could not read username" in err or "terminal prompts disabled" in err
                            or "authentication failed" in err or "authentication required" in err):
        return ("the https remote asked for a sign-in, and sync uses no stored credentials: use the repository's ssh address "
                "(git@host:owner/repo.git) with this machine's key as a deploy key. Nothing was changed")
    return "the hub did not answer: nothing was changed"


def _hub_has_main(repo: Path, hub) -> bool:
    """Does the hub have a main? Asked of the hub itself. A hub that does not answer stops the sync (never "no main")."""
    done = _transfer(repo, "ls-remote", hub, "refs/heads/main")
    if done.returncode != 0:
        raise OutboxError(no_answer(done, hub))
    return bool(done.stdout.strip())


HOSTS_QUARANTINE = "refs/sync/quarantine/hosts"


def _quarantined(repo: Path) -> list[str]:
    out = git(repo, "for-each-ref", "--format=%(refname)", "refs/sync/quarantine/").stdout
    return [r for r in out.split() if r]


def _drop_quarantine(repo: Path) -> None:
    """Nothing in quarantine is kept after a refusal, so git can drop the data."""
    for name in _quarantined(repo):
        git(repo, "update-ref", "-d", name)


def _within_caps(repo: Path) -> bool:
    """Is everything quarantined (main and the other machines' branches together) that is new to this machine within the caps?
    Measured after the download: the limit stops the use of the data, the time limit bounds the download."""
    have = [r for r in ("refs/sync/main", *git(repo, "for-each-ref", "--format=%(refname)", outbox_trust.HOST_REFS + "/").stdout.split()) if outbox_trust._exists(repo, r)]
    quarantined = _quarantined(repo)
    if not quarantined:
        return True
    spec = [*quarantined, "^HEAD", *(f"^{r}" for r in have)]
    count = int(git(repo, "rev-list", "--count", *spec).stdout.strip() or 0)
    if count > MAX_RANGE_COMMITS:
        return False
    size = git(repo, "rev-list", "--objects", "--disk-usage", *spec).stdout.strip()
    return int(size or 0) <= MAX_RANGE_BYTES


_DELETABLE: set[str] = set()                       # the one branch a leaving machine may delete on the hub, for that one push


def _push_allowed(refspec: str) -> bool:
    src, _, dest = refspec.partition(":")
    return src in _APPROVED or (src == "" and dest in _DELETABLE)


def _transfer(repo: Path, op: str, hub: Path | outbox_remote.Remote, *refspecs: str):
    """The one place that fetches or pushes. op is "fetch" or "push"; hub is an absolute local folder, or a Remote
    (outbox_remote: only the protocol of that remote is allowed, no redirect, no credential helper, no prompt, and for
    ssh only this machine's own key). For a local folder network protocols are off (only the file transport is allowed)
    and the hub's hooks do not run (the setting reaches the receiving process too). There is no force: a "+" refspec
    is refused, and so is anything that looks like an option."""
    if op not in ("fetch", "push", "ls-remote") or any(r.startswith("-") or (op == "push" and r.startswith("+")) for r in refspecs):
        raise OutboxError("no forced push and no options in a refspec")
    outbox_remote.check_repo_config(repo)
    if op == "push" and any(not _push_allowed(r) for r in refspecs):
        raise OutboxError("nothing is pushed that was not judged right before")
    quiet = () if op == "ls-remote" else ("-q",)
    if isinstance(hub, outbox_remote.Remote) and hub.network:
        extra, env = outbox_remote.transport(hub, outbox.signing_key())
        return outbox._run_git(repo, (op, *quiet, hub.spec, *refspecs), check=False, env=env, extra=extra, timeout=FETCH_TIMEOUT_S)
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
    args = (op, *quiet, f"--{side}={command}", str(hub), *refspecs)
    return outbox._run_git(repo, args, check=False, env={"GIT_ALLOW_PROTOCOL": "file"}, extra=extra, timeout=FETCH_TIMEOUT_S)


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
    rels = sorted(r for r in outbox._head_notes(repo) if r not in synced)
    tracked = set(_blobs(repo, "HEAD", [outbound.DOCUMENTS_DIR]))      # one listing, not one per note
    sides = {rel: rel[: -len(".md")] + outbound.SIDECAR_SUFFIX for rel in rels}

    def judge_group(group: list[str]):
        def judge(collect) -> None:
            for rel in group:
                outbox_merge._why_not(repo, "M", "100644", rel, policy, collect)
                if sides[rel] in tracked:
                    outbox_merge._why_not(repo, "M", "100644", sides[rel], policy, collect)
        return judge

    given = scan
    for i, rel in enumerate(rels):
        if i % outbound.SCAN_GROUP == 0:             # one scanner run per group of notes; only one group's texts are held
            group = rels[i:i + outbound.SCAN_GROUP]
            scan = None                              # the last group's texts go before this group's are read
            scan = outbound.primed_scan(given, judge_group(group))
        side = sides[rel]
        has_side = side in tracked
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


def trust_machine(kb: Path, host: str, typed: str, *, again: bool = False) -> None:
    """The owner pins a machine's key (see outbox_trust.confirm_host). No network."""
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if outbox._real(Path(kb)) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    with outbox._locked(repo):
        if not outbox_merge.recover(repo):
            raise OutboxError("a failed merge could not be cleaned up: see sync status")
        outbox_hosts.confirm_host(repo, host, typed, again=again)


def rekey_machine(kb: Path, *, anyway: bool = False) -> tuple[str, str, str]:
    """A new id and key for this machine (see outbox_hosts.rekey). Returns (old id, new id, new fingerprint)."""
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if outbox._real(Path(kb)) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    with outbox._locked(repo):
        if not outbox_merge.recover(repo):
            raise OutboxError("a failed merge could not be cleaned up: see sync status")
        done = outbox_hosts.rekey(repo, anyway=anyway)
        _write_config(left=None, joining=None)
        return done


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


@dataclass
class MoveResult:
    pushed: bool = False                       # this machine put its accepted main on the new remote
    waiting: int = 0                           # machines of the set not seen on the new remote yet
    joined: bool = False                       # the new remote's main and the one this machine accepted were two mains: both were merged


def _two_mains_can_be_joined(repo: Path, tip: str, accepted: str) -> bool:
    """For remote set only (the owner runs it by hand): the new remote's main, signed by a key this machine trusts, does not
    continue the main this machine accepted, but both are children of a commit this machine accepted (they share one), and the
    new commits of both sides pass the revoked-key check with the revokes of both counted."""
    base = git(repo, "merge-base", tip, accepted, check=False).stdout.strip()
    if not base:
        return False
    state = outbox_trust.trust_state(repo, [tip])
    named = outbox_trust._embedded_keys(repo, outbox_trust._rev_list(repo, [tip, accepted, f"^{base}"]))
    return not any(key in state.revoked and not any(outbox_trust._is_ancestor(repo, sha, r) for r in state.revoked_at.get(key, []))
                   for sha, key in named.items())


def move_remote(kb: Path, url: str, *, allow_local: bool = False) -> MoveResult:
    """Store a remote and, when this machine has accepted a main before, move the set onto it. The new remote must be empty, or
    hold a main this machine trusts (by the usual rules, so a foreign or rewritten main is refused). On an empty one this
    machine's accepted main and its branch are sent (through the one sender, so re-judged); a remote that is behind this machine
    gets the accepted main on top of its own. previous_hub keeps the machines not seen on the new remote yet, until each is.
    A stop leaves nothing half done that a second run does not finish. Nothing runs before the address is checked."""
    kb = Path(kb)
    remote = outbox_remote.parse_remote(url, allow_local=allow_local)
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if outbox._real(kb) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    config = outbox._read_json(outbox.sync_dir() / "config.json", {})
    if config.get("left"):
        raise OutboxError("this machine left the set")
    hub = parse_hub(remote.spec) if remote.kind == "file" else remote
    if isinstance(hub, Path) and (not hub.is_dir() or git(hub, "rev-parse", "--is-bare-repository", check=False).stdout.strip() != "true"):
        raise OutboxError("remote set never creates the repository: it must exist and be a bare git repository")
    result = MoveResult()
    with outbox._locked(repo):
        accepted = outbox_trust.accepted_main()                # a missing or damaged trust list stops here
        old = "remote" if config.get("remote") and config.get("remote") != url else ("folder" if config.get("hub") and not config.get("remote") else None)
        pending: list[str] = []
        if accepted is not None and outbox_trust._exists(repo, accepted):
            if not outbox_merge.recover(repo):
                raise OutboxError("a failed merge could not be cleaned up: see sync status")
            policy = outbound.load_stored_policy()
            send_main = True
            try:
                if _hub_has_main(repo, hub):
                    if _transfer(repo, "fetch", hub, f"+refs/heads/main:{QUARANTINE}").returncode != 0:
                        raise OutboxError("could not read main from the new remote: nothing was changed")
                    tip = outbox_trust.judge_tip(repo, QUARANTINE)
                    if not tip.trusted and tip.reason == "rewrite" and _two_mains_can_be_joined(repo, tip.sha, accepted):
                        git(repo, "update-ref", "refs/sync/main", tip.sha)          # two mains: merge it like any main, both sides' notes stay
                        _retake_if_policy_changed(repo, policy, None)
                        merged = outbox_merge.merge_ref(repo, "refs/sync/main", policy=policy, scan=None,
                                                        before_commit=_remember(repo, SyncResult(True)))
                        if not merged.ok:
                            raise OutboxError(f"the two mains could not be merged ({merged.reason or 'error'}): nothing was moved")
                        outbox_trust.advance_accepted(repo, tip.sha)
                        result.joined = True
                        send_main = False
                    elif not tip.trusted:
                        raise OutboxError("that remote's main does not continue the main this machine accepted (it was written without it): "
                                          "nothing was changed" if tip.reason == "rewrite" else
                                          "that remote already has a main this machine does not trust: nothing was changed")
                    else:
                        send_main = tip.sha != accepted and outbox_trust._is_ancestor(repo, tip.sha, accepted)   # it is behind this machine
            finally:
                _drop_quarantine(repo)
            if send_main:
                try:
                    sent = _send(repo, hub, accepted, "refs/heads/main", policy, None, SyncResult(True))
                except OutboxError as exc:
                    raise OutboxError("the accepted main holds notes this machine would hold back now (an excluded project that another "
                                      "machine wrote), and a policy refresh cannot change a main others signed: nothing was moved. A machine "
                                      "that shares every project moves first; this one follows it") from exc
                if sent != "sent":
                    raise OutboxError("the new remote did not take the main: nothing was moved")
                result.pushed = True
            if _send(repo, hub, "HEAD", f"refs/heads/{outbox.BRANCH_PREFIX}{outbox.host_id()}", policy, None, SyncResult(True)) != "sent":
                raise OutboxError("the new remote did not take this machine's branch: run it again")
            if old is not None:
                pending = [r["id"] for r in outbox_hosts.host_rows(repo) if r["state"] == "trusted" and not r["retired"]]     # a stranger is not waited for
        keep = config.get("previous_hub") if config.get("remote") == url else None            # the same address again: who is missing stays
        _write_config(remote=url, previous_hub=({"kind": old, "pending": pending} if old and pending else keep))
    result.waiting = len(pending)
    return result


@dataclass
class ReclaimResult:
    commit: str = ""                           # the commit now on the hub's main
    replaced: str = ""                         # the tip it was put on top of ("" when the hub had no main)
    writer: str = ""


def _newest_good_main(repo: Path, tip: str, accepted: str) -> str | None:
    """The newest commit below the bad tip that this machine would accept by the usual rules and that moves forward from the
    main it accepted (what other machines wrote before the bad writer came). None when there is none (main was rewritten)."""
    for sha in outbox_trust._rev_list(repo, [tip, f"^{accepted}"], "-n", "200", "--topo-order")[1:]:
        if outbox_trust.judge_tip(repo, sha, _inner=True).trusted:
            return sha
    return accepted if outbox_trust._is_ancestor(repo, accepted, tip) else None


def _reclaim_look(repo: Path, hub) -> dict:
    """What a reclaim would cover, read under the lock: the accepted main, the hub's bad tip (None: no main), who wrote it, and
    the newest good main below it. Refuses when there is nothing to reclaim or this machine may not."""
    if not outbox_merge.recover(repo):
        raise OutboxError("a failed merge could not be cleaned up: see sync status")
    accepted = outbox_trust.accepted_main()                    # a missing or damaged trust list stops here
    if accepted is None or not outbox_trust._exists(repo, accepted):
        raise OutboxError("this machine has not accepted a main: there is nothing to put back")
    if not outbox_trust._own_key_in(repo, accepted, outbox_trust.trust_state(repo, [accepted])):
        raise OutboxError("only a machine whose key is part of main may reclaim: confirm this machine first")
    info = {"accepted": accepted, "tip": None, "host": None, "fingerprint": None, "good": None}
    try:
        if _hub_has_main(repo, hub):
            if _transfer(repo, "fetch", hub, f"+refs/heads/main:{QUARANTINE}").returncode != 0:
                raise OutboxError("could not read main from the hub: nothing was changed")
            tip = outbox_trust.judge_tip(repo, QUARANTINE)
            if tip.trusted:
                raise OutboxError("main on the hub is one this machine trusts: there is nothing to reclaim (run sync now)")
            info.update(tip=tip.sha, host=tip.host, fingerprint=tip.fingerprint, good=_newest_good_main(repo, tip.sha, accepted))
    finally:
        _drop_quarantine(repo)
    return info


def reclaim_machine(kb: Path, hub_spec=None, *, ask) -> ReclaimResult:
    """Put a good main back on top of a main that is untrusted or was rewritten. First this machine takes what is good: the
    newest main below the bad tip that it would accept by the usual rules (what others wrote before the bad writer came), so
    their newer notes are not undone; only when there is none (main was rewritten) is the main it accepted the tree. Then one
    signed commit: its parent is the hub's current tip, its tree that good main, its trailer names what it replaced and who
    wrote it (the owner types that writer's id or fingerprint, to say its access is gone). It goes through the one sender as a
    fast-forward; if the hub's main moved meanwhile, it stops (once, no loop). Only a machine whose key is part of main may do
    it. The lock is not held while the owner types: what was shown is read again afterwards. Every step can be run again: a
    stop before the push changes nothing, and a stop after it leaves a main that the next sync accepts."""
    kb = Path(kb)
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    if outbox._real(kb) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    cfg = outbox._read_json(outbox.sync_dir() / "config.json", {})
    if cfg.get("left"):
        raise OutboxError("this machine left the set")
    hub, _from_remote, _source = _resolve_hub(cfg, hub_spec)
    moved = ("main moved while reclaiming (was it written again?): nothing was changed. "
             "Remove that machine's access first, then run sync reclaim again")
    with outbox._locked(repo):
        shown = _reclaim_look(repo, hub)
    known = [x for x in (shown["host"], shown["fingerprint"]) if x]
    typed = ask({"host": shown["host"], "fingerprint": shown["fingerprint"], "tip": shown["tip"], "accepted": shown["accepted"]}).strip()
    if typed not in (known or ["unknown"]):
        raise OutboxError("what was typed is not the writer of that main: nothing was changed")
    with outbox._locked(repo):
        info = _reclaim_look(repo, hub)                        # the lock was let go while the owner typed: is it still what was shown?
        if (info["tip"], info["accepted"]) != (shown["tip"], shown["accepted"]):
            raise OutboxError(moved)
        bad, good = info["tip"], info["good"] or info["accepted"]
        policy = outbound.load_stored_policy()
        if good != info["accepted"]:                           # take what is good first: accept it and merge it like any main
            git(repo, "update-ref", "refs/sync/main", good)
            _retake_if_policy_changed(repo, policy, None)
            merged = outbox_merge.merge_ref(repo, "refs/sync/main", policy=policy, scan=None, before_commit=_remember(repo, SyncResult(True)))
            if not merged.ok:
                raise OutboxError(f"the good main below it could not be merged ({merged.reason or 'error'}): nothing was reclaimed")
            outbox_trust.advance_accepted(repo, good)
        writer = info["host"] or info["fingerprint"] or "unknown"
        parent = ("-p", bad, "-p", good) if bad else ("-p", good)     # the good main as a second parent keeps every revoke and confirmation in main's history
        sha = git(repo, "commit-tree", "-S", git(repo, "rev-parse", f"{good}^{{tree}}").stdout.strip(), *parent, "-m", "sync: reclaim main", "-m",
                  f"{outbox_trust.RECLAIM_KEY}: {bad or outbox_trust.NO_MAIN} {writer}").stdout.strip()
        if not outbox_trust.own_commit_signed(repo, sha):
            raise OutboxError("the reclaim commit is not signed by this machine's key: nothing was pushed")
        if _hub_ref(repo, hub, "refs/heads/main") != bad:      # asked again right before: the hub's main is still the tip that was judged
            raise OutboxError(moved)
        try:
            sent = _send(repo, hub, sha, "refs/heads/main", policy, None, SyncResult(True))
        except OutboxError as exc:                             # a tip this machine does not have is not known to the sender
            raise OutboxError(moved) from exc
        if sent != "sent":
            raise OutboxError(moved)
        outbox_trust.advance_accepted(repo, sha)
    return ReclaimResult(sha, bad or "", writer)


@dataclass
class JoinResult:
    fingerprint: str = ""
    backup: str = ""                           # the copy of the KB made before anything else (a path in the state folder)
    pinned: str | None = None                  # the machine whose fingerprint the owner typed
    first: bool = False                        # the hub had no main: this machine wrote it
    unconfirmed: bool = False                  # its key is not part of main yet
    key_needed: bool = False                   # first run to a network remote: stopped before any fetch, so the key can be added
    public_key: str = ""                       # this machine's public key (the deploy key to add)
    public_key_path: str = ""


def _backup_kb(kb: Path) -> str:
    """A private tarball of the notes, made before join touches anything. Returns its path."""
    folder = outbox.sync_dir()
    outbox._private_dir(folder)
    out = folder / "backup-before-join.tar.gz"
    n = 1
    while out.exists():
        n += 1
        out = folder / f"backup-before-join-{n}.tar.gz"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle, tarfile.open(fileobj=handle, mode="w:gz") as tar:
        if (kb / "documents").is_dir():
            tar.add(kb / "documents", arcname="documents")
    return str(out)


def _write_config(**changes) -> None:
    path = outbox.sync_dir() / "config.json"
    config = outbox._read_json(path, {})
    for key, value in changes.items():
        if value is None:
            config.pop(key, None)
        else:
            config[key] = value
    outbox._write_state(path, json.dumps(config))


def join_machine(kb: Path, *, hub_spec=None, remote_spec: str | None = None, ask) -> JoinResult:
    """Bring this machine into an owner's set. The repository must exist (join never creates it). Nothing is trusted
    before the owner types the fingerprint of one machine already in the set (ask(rows) returns what was typed); this
    machine's own key is part of main only when a machine in the set confirms it, on its next sync. A run that stopped
    can be run again: the first part is not repeated."""
    if (hub_spec is None) == (remote_spec is None):
        raise OutboxError("give either --remote <url> or --hub <folder>")
    kb = Path(kb)
    if remote_spec is not None:
        outbox_remote.parse_remote(remote_spec)            # the allowed forms only; the address is never echoed
        stored = {"remote": remote_spec, "hub": None}
    else:
        hub = parse_hub(hub_spec)
        if not hub.is_dir() or git(hub, "rev-parse", "--is-bare-repository", check=False).stdout.strip() != "true":
            raise OutboxError("join never creates the repository: it must exist and be a bare git repository")
        stored = {"hub": str(hub), "remote": None}
    started = bool(outbox._read_json(outbox.sync_dir() / "config.json", {}).get("joining"))
    if outbox.outbox_repo() is not None and not started:
        raise OutboxError("this machine already has an outbox: use sync now (after a revoke, sync rekey)")
    result = JoinResult()
    if not started:
        result.backup = _backup_kb(kb)                     # the state folder exists from here
    _write_config(joining=True, **stored)                  # before init: a stop anywhere after this can be run again
    if outbox.outbox_repo() is None:
        outbox.init_local(None, kb)
    result.fingerprint = outbox_trust.own_fingerprint()
    shown = outbox._read_json(outbox.sync_dir() / "config.json", {}).get("key_shown")
    if remote_spec is not None and outbox_remote.parse_remote(remote_spec).kind == "ssh" and shown != result.fingerprint:
        # The remote cannot know this key yet: show it once and stop before the first fetch. The next run goes on.
        key = outbox.signing_key()
        if key is None:
            raise OutboxError("this outbox has no signing key: run reflect sync join again")
        pub = key.with_name(key.name + ".pub")
        result.key_needed, result.public_key, result.public_key_path = True, pub.read_text(encoding="utf-8").strip(), str(pub)
        _write_config(key_shown=result.fingerprint)
        return result
    first = sync_now(kb, hub_spec)
    if first.ok:
        confirmed = outbox_trust.load_trust()["confirmed"]          # from the state, so a run repeated after a stop says the same
        if confirmed:
            result.pinned, result.unconfirmed = sorted(confirmed.values())[0], first.unconfirmed
        else:
            result.first = True
    elif first.reason == "untrusted_tip":
        repo = outbox.outbox_repo()
        rows = [r for r in outbox_hosts.host_rows(repo) if r["state"] == "pending"]
        if not rows:
            raise OutboxError("the hub's main is from a machine this machine has not seen: nothing to pin. Ask the owner")
        typed = ask(rows).strip()
        hit = [r for r in rows if r["fingerprint"] == typed]
        if len(hit) != 1:
            raise OutboxError("no machine seen on the hub has that fingerprint: nothing was pinned. Run sync join again")
        trust_machine(kb, hit[0]["id"], typed)
        second = sync_now(kb, hub_spec)
        if not second.ok:
            raise OutboxError(f"the sync after pinning stopped ({second.reason}): run sync join again")
        result.pinned, result.unconfirmed = hit[0]["id"], second.unconfirmed
    else:
        raise OutboxError(f"the first sync stopped ({first.reason}): run sync join again")
    _write_config(joining=None)
    return result


def _hub_ref(repo: Path, hub, ref: str) -> str | None:
    """What this hub answers now for one ref (the commit), or None when it has none. A hub that does not answer stops."""
    done = _transfer(repo, "ls-remote", hub, ref)
    if done.returncode != 0:
        raise OutboxError(no_answer(done, hub))
    sha = done.stdout.split("\t")[0].strip()
    return sha if outbox_trust._SHA.fullmatch(sha) else None


def leave_machine(kb: Path, hub_spec=None) -> str:
    """Leave the set: a last sync, this machine's host file marked retired (signed) and shared, the tag retired/host/<id>
    on the hub and this machine's branch deleted there. What is on main stays. It can be run again after a stop: a file
    already retired is not committed again, a tag that is already there from this machine is accepted, and a branch that is
    already gone is not deleted twice. The tag goes through the one sender, so what it carries is judged like any push.
    Returns the id."""
    kb = Path(kb)
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    host = outbox.host_id()
    finishing = bool(outbox._read_json(outbox.sync_dir() / "config.json", {}).get("left"))
    if not finishing:
        if not sync_now(kb, hub_spec).ok:
            raise OutboxError("the last sync did not finish: this machine did not leave")
        rel = f"{outbox_hosts.HOSTS_DIR}/{host}.yaml"
        with outbox._locked(repo):
            text, _why = outbound.read_capped(repo / rel)
            info = outbox_trust.parse_host_file(rel, text) if text is not None else None
            if info is None or info["status"] != "retired":
                (repo / rel).write_text(yaml.safe_dump({"id": host, "key": outbox_trust.public_key(), "status": "retired"}, sort_keys=True),
                                        encoding="utf-8")
                git(repo, "add", "--", rel)
                git(repo, "commit", "-q", "--allow-empty", "-m", "sync: leave")
                outbox._update_state(commits=1)
        if not sync_now(kb, hub_spec).ok:
            raise OutboxError("sharing that this machine left did not finish: run sync leave again")
    hub, _from_remote, _source = _resolve_hub(outbox._read_json(outbox.sync_dir() / "config.json", {}), hub_spec)
    tag, branch = f"refs/tags/retired/host/{host}", f"refs/heads/{outbox.BRANCH_PREFIX}{host}"
    with outbox._locked(repo):
        there = _hub_ref(repo, hub, tag)
        if there is not None:
            if not (outbox_trust._exists(repo, there) and outbox_trust.own_commit_signed(repo, there)):
                raise OutboxError("a tag of that name is on the hub and is not this machine's: ask the owner")
        else:
            policy = outbound.load_stored_policy()
            for _attempt in range(2):                      # a secret that arrived in between is removed first, then the clean commit goes
                sent = _send(repo, hub, "HEAD", tag, policy, None, SyncResult(True))
                if sent != "refused":
                    break
            if sent != "sent":
                raise OutboxError(f"the tag was not sent ({sent}): run sync leave again")
            git(repo, "update-ref", tag, git(repo, "rev-parse", "HEAD").stdout.strip())
        _write_config(left=True)                           # from here this machine does not sync, and a rerun only finishes
        if _hub_ref(repo, hub, branch) is not None:
            _DELETABLE.add(branch)
            try:
                gone = _transfer(repo, "push", hub, f":{branch}").returncode == 0
            finally:
                _DELETABLE.discard(branch)
            if not gone:
                raise OutboxError("the hub did not take the branch removal: run sync leave again")
    return host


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


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_APPROVED: set[str] = set()                     # commits whose new content was judged in this run; only these may be pushed


def _tree_full(repo: Path, rev: str = "HEAD") -> dict[str, tuple[str, str]]:
    tree: dict[str, tuple[str, str]] = {}
    for line in filter(None, git(repo, "ls-tree", "-r", "-z", rev).stdout.split("\0")):
        meta, _, path = line.partition("\t")
        mode, _kind, blob = meta.split()
        tree[path] = (mode, blob)
    return tree


def _new_files(repo: Path, sha: str, tips: list[str]) -> set[tuple[str, str, str]]:
    """(blob, path, mode) of every file that any commit new to the hub adds or changes (a merge: against each parent), so the
    same text at two paths is two entries. Read from the commits' own diffs, not from a list of objects, which names a blob
    only once."""
    out = git(repo, "log", "-z", "-m", "--raw", "--no-renames", "--no-abbrev", "--format=", sha, *[f"^{t}" for t in tips]).stdout
    tokens = out.split("\0")
    files: set[tuple[str, str, str]] = set()
    i = 0
    while i < len(tokens):
        if tokens[i].startswith(":"):
            parts = tokens[i][1:].split()
            path = tokens[i + 1] if i + 1 < len(tokens) else ""
            if len(parts) >= 5 and parts[4][0] != "D" and set(parts[3]) != {"0"}:
                files.add((parts[3], path, parts[1]))
            i += 2
        else:
            i += 1
    on_hub = [_tree_full(repo, t) for t in tips]                    # a merge is diffed against each parent: what the hub's tips have is not new
    return {(b, p, m) for b, p, m in files if not any(t.get(p, ("", ""))[1] == b for t in on_hub)}


JUDGE_BATCH_BYTES = 16 * 1024 * 1024               # file text is read this much at a time when a history is judged


def _judge_new_content(repo: Path, sha: str, policy, scan, tips: list[str]) -> dict[tuple[str, str], str]:
    """(blob, path) -> reason for every file, in the whole history of this commit that the hub does not have yet (the
    commit's own history without the hub's answer for this machine's branch and for main), that the stored policy holds.
    The committed content is judged, never the working copy. A note is judged as a note, a record as a record, a host file
    by its shape, the .gitignore by being exactly what the outbox writes, a sidecar for secrets only (it is held with its
    note); a link or any other path is held. No verdict is remembered. The text goes into a scratch folder at its own
    relative path, so the folder rules see it."""
    todo = _new_files(repo, sha, tips)
    scratch = outbox._private_dir(outbox.sync_dir() / "regate-scratch")
    held: dict[tuple[str, str], str] = {}
    sizes = outbox.blob_sizes(repo, sorted({b for b, _p, _m in todo}))
    cap = outbound.MAX_NOTE_BYTES
    ordered = sorted(todo)
    for blob, path, _mode in ordered:                               # too big (or missing): held without reading it
        if sizes.get(blob, cap + 1) > cap:
            held[(blob, path)] = "path"
    batch: list[tuple[str, str, str]] = []
    weight = 0
    for entry in [e for e in ordered if (e[0], e[1]) not in held]:  # the rest is read and judged in batches of bounded size
        batch.append(entry)
        weight += sizes[entry[0]]
        if weight >= JUDGE_BATCH_BYTES:
            _judge_batch(repo, batch, policy, scan, scratch, held)
            batch, weight = [], 0
    if batch:
        _judge_batch(repo, batch, policy, scan, scratch, held)
    return held


def _judge_batch(repo: Path, batch: list[tuple[str, str, str]], policy, scan, scratch: Path, held: dict[tuple[str, str], str]) -> None:
    texts = outbox.cat_blobs(repo, sorted({b for b, _p, _m in batch}))
    scan = outbound.primed_scan(scan, lambda collect: _judge_files(repo, batch, texts, policy, collect, scratch, {}))   # one scanner run
    _judge_files(repo, batch, texts, policy, scan, scratch, held)


def _judge_files(repo: Path, batch: list[tuple[str, str, str]], texts: dict[str, bytes], policy, scan, scratch: Path,
                 held: dict[tuple[str, str], str]) -> None:
    for blob, path, mode in batch:
        raw = texts.get(blob)
        text = raw.decode("utf-8", "replace") if raw is not None else None
        if raw is None or mode not in ("100644", "100755") or outbox_merge._unsafe_name(path):
            held[(blob, path)] = "path"
        elif path == ".gitignore":
            if text != outbox.outbox_ignore_text():
                held[(blob, path)] = "path"                         # the outbox writes this file; nothing else may be in it
        elif outbox_trust.is_host_path(path):
            if outbox_trust.parse_host_file(path, text or "") is None:
                held[(blob, path)] = "host_file"
        elif outbound.classify(path) == "sidecar":
            hits = outbound.secret_reasons([text or ""], scan, allow_without_scanner=policy.allow_without_gitleaks)
            if hits:
                held[(blob, path)] = hits[0]
        elif outbox_merge._is_record(path):
            if reason := outbox_merge._record_reason(text or "", policy, scan):
                held[(blob, path)] = reason
        elif outbound.classify(path) == "note":
            target = scratch / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            try:
                reason = outbox_merge._why_not(scratch, "M", "100644", path, policy, scan)
            finally:
                target.unlink(missing_ok=True)
            if reason:
                held[(blob, path)] = reason
        else:
            held[(blob, path)] = "path"                             # nothing else may be shared


def _replace_unpushed(repo: Path, held: dict[tuple[str, str], str], tips: list[str], build_on: list[str]) -> None:
    """The commits that were never pushed held content the gate holds: replace them by ONE signed commit with the same
    tree, where each held file goes back to the version the hub already has (or is removed when it has none). Its parents
    are what already left (this machine's branch on the hub, the hub's main), so nothing that was pushed is rewritten
    and no force is needed. Sync-Confirm and Sync-Revoke lines of the replaced commits are carried over."""
    tree = _tree_full(repo)
    gone = {p for p, (_m, b) in tree.items() if (b, p) in held}
    gone |= {p[: -len(".md")] + outbound.SIDECAR_SUFFIX for p in gone if p.endswith(".md")}
    older = [_tree_full(repo, t) for t in build_on]
    scratch_index = outbox.sync_dir() / "replace.index"
    env = {"GIT_INDEX_FILE": str(scratch_index)}
    try:
        git(repo, "read-tree", "HEAD", env=env)
        listed = set(git(repo, "ls-files", "-z", env=env).stdout.split("\0"))
        for path in sorted(gone & listed):
            before = next((t[path] for t in older if path in t), None)
            if before is None:
                git(repo, "update-index", "--force-remove", "--", path, env=env)
            else:
                git(repo, "update-index", "--add", "--cacheinfo", f"{before[0]},{before[1]},{path}", env=env)
        new_tree = git(repo, "write-tree", env=env).stdout.strip()
    finally:
        scratch_index.unlink(missing_ok=True)
    lines: list[str] = []
    for sha in outbox_trust._rev_list(repo, ["HEAD", *[f"^{t}" for t in tips]]):
        message = git(repo, "cat-file", "commit", sha).stdout.partition("\n\n")[2]
        lines += [x for x in message.rstrip("\n").rsplit("\n\n", 1)[-1].split("\n") if outbox_trust._TRAILER.fullmatch(x)]
    parents = list(build_on)
    if not parents:
        root = git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.split()[0]
        if git(repo, "rev-parse", f"{root}^{{tree}}").stdout.strip() != EMPTY_TREE:
            raise OutboxError("the shared root commit is not empty: nothing was replaced")
        parents = [root]
    args = ["commit-tree", "-S", new_tree, *[x for p in parents for x in ("-p", p)],
            "-m", "sync: replace commits that held a file the gate holds"]
    args += ["-m", "\n".join([*dict.fromkeys(lines), f"{outbox_trust.REPLACE_KEY}: 1"])]   # attribution reads what it wrote (a merge of two parents)
    sha = git(repo, *args).stdout.strip()
    git(repo, "update-ref", git(repo, "symbolic-ref", "HEAD").stdout.strip(), sha)
    git(repo, "reset", "-q", "--hard", "HEAD")
    outbox._update_state(commits=1)


def _hub_tips(repo: Path, hub) -> tuple[list[str], str | None]:
    """(what this hub has, this machine's branch there). Asked of the hub NOW (never local refs, which can be stale or belong
    to another hub) and only commits this machine has. The first list only leaves objects out of the judging: it may hold a
    main this machine does not trust. No answer: nothing, so everything is judged."""
    own = f"refs/heads/{outbox.BRANCH_PREFIX}{outbox.host_id()}"
    done = _transfer(repo, "ls-remote", hub, "refs/heads/main", own)
    if done.returncode != 0:
        return [], None
    found = {}
    for line in done.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if outbox_trust._SHA.fullmatch(sha) and outbox_trust._exists(repo, sha):
            found[ref] = sha
    return list(dict.fromkeys(found.values())), found.get(own)


def _build_on(repo: Path, own_tip: str | None) -> list[str]:
    """What a replacement commit may have as a parent and restore files from: this machine's branch on the hub when its
    own key signed that tip, and the main this machine accepted. Never a main it did not accept (an untrusted tip)."""
    out = []
    pushed = f"{PUSHED_REFS}/{outbox.host_id()}"
    if (own_tip and outbox_trust._exists(repo, pushed)         # a tip the hub names counts only when this machine pushed it (or an earlier one)
            and git(repo, "merge-base", "--is-ancestor", own_tip, pushed, check=False).returncode == 0
            and outbox_trust.own_commit_signed(repo, own_tip)):
        out.append(own_tip)
    accepted = outbox_trust.accepted_main()
    if accepted and outbox_trust._exists(repo, accepted) and accepted not in out:
        out.append(accepted)
    return out


def _send(repo: Path, hub, src: str, dest: str, policy, scan, result: SyncResult) -> str:
    """The one function that sends. It judges exactly the content the hub does not have yet in the commit it is about to
    push, right before the push (_judge_new_content), and pushes that exact commit: _transfer refuses a push of any commit
    this run did not judge. Held content in the never-pushed commits is replaced by one clean commit (_replace_unpushed);
    a secret stops this sync (push_refused), anything else goes on in the same run. Returns "sent", "failed" or "refused"."""
    tips, own_tip = _hub_tips(repo, hub)
    sha = git(repo, "rev-parse", f"{src}^{{commit}}").stdout.strip()
    held = _judge_new_content(repo, sha, policy, scan, tips)
    if held:
        if src != "HEAD":
            raise OutboxError("a commit built from the judged one holds content that was not judged")
        _replace_unpushed(repo, held, tips, _build_on(repo, own_tip))
        sha = git(repo, "rev-parse", "HEAD").stdout.strip()
        result.removed_before_push += len({p for _b, p in held})
        still = _judge_new_content(repo, sha, policy, scan, tips)       # the replacement is judged like anything else
        if still or any(r.startswith("secret") for r in held.values()):
            outbox._update_state(push_refused=1)
            result.push_refused += 1
            return "refused"
    _APPROVED.add(sha)
    try:
        pushed = _transfer(repo, "push", hub, f"{sha}:{dest}").returncode == 0
    finally:
        _APPROVED.discard(sha)                             # an approval is for this one push
    if not pushed:
        return "failed"
    outbox._update_state(pushes=1)
    if dest.startswith("refs/heads/host/"):
        mine = dest[len('refs/heads/host/'):]
        git(repo, "update-ref", f"{outbox_trust.HOST_REFS}/{mine}", sha)    # the hub has it now
        git(repo, "update-ref", f"{PUSHED_REFS}/{mine}", sha)              # what this machine itself pushed: the hub cannot move it
    return "sent"


def _see_previous_hub_machines(repo: Path) -> None:
    """After a move to a new remote: a machine counts as moved once its branch is on the new remote. The note of the old hub
    is dropped when every machine of the set was seen."""
    config = outbox._read_json(outbox.sync_dir() / "config.json", {})
    previous = config.get("previous_hub")
    if not isinstance(previous, dict) or not isinstance(previous.get("pending"), list):
        return
    seen = {name.rsplit("/", 1)[1] for name in _quarantined(repo) if name.startswith(HOSTS_QUARANTINE + "/")}
    left = [h for h in previous["pending"] if h not in seen]
    if len(left) != len(previous["pending"]):
        _write_config(previous_hub=({**previous, "pending": left} if left else None))


def _record_reclaimed_main(repo: Path, main: str) -> None:
    """Make main an ancestor of this machine's branch without changing a file (its histories may be unrelated, and a
    merge of an older tree would undo what other machines wrote since): one signed commit with this tree and both parents."""
    if outbox_trust._is_ancestor(repo, main, "HEAD"):
        return
    sha = git(repo, "commit-tree", "-S", "HEAD^{tree}", "-p", "HEAD", "-p", main, "-m", "sync: merge a reclaimed main").stdout.strip()
    git(repo, "update-ref", "HEAD", sha)
    outbox._update_state(commits=1)


def _fail(result: SyncResult, reason: str) -> SyncResult:
    result.ok, result.reason = False, reason
    outbox._update_state(**{"refused_" + (f"untrusted_tip_{result.tip_reason}" if reason == "untrusted_tip" and result.tip_reason else reason): 1})
    return result


def _resolve_hub(cfg: dict, hub_spec) -> tuple[Path | outbox_remote.Remote, bool, str]:
    """(hub, from the stored remote, "folder" or "remote"): a folder given for this run, else the stored remote, else the
    folder of an earlier run."""
    if hub_spec is not None:                               # (a URL is refused before anything else runs)
        return parse_hub(hub_spec), False, "folder"
    if cfg.get("remote"):
        remote = outbox_remote.parse_remote(cfg["remote"], allow_local=True)
        return (parse_hub(remote.spec) if remote.kind == "file" else remote), True, "remote"
    if cfg.get("hub"):
        return parse_hub(cfg["hub"]), False, "folder"
    raise OutboxError("no hub given: run sync now --hub <folder> once, or store a remote with sync remote set")


def sync_now(kb: Path, hub_spec: str | os.PathLike[str] | None = None, *, scan=None, policy=None) -> SyncResult:
    """Merge the hub's main into this machine's host branch, then publish. Counts only; see the module doc."""
    cfg = outbox._queue().read_config()
    if cfg.get("left"):
        raise OutboxError("this machine left the set: run reflect sync rekey to come back as a new machine")
    hub, from_remote, source = _resolve_hub(cfg, hub_spec)
    repo = outbox.outbox_repo()
    if repo is None:
        raise OutboxError("run sync init first")
    kb = Path(kb)
    if outbox._real(kb) != outbox.bound_kb():
        raise OutboxError("this machine's outbox is bound to another KB")
    result = SyncResult(True, source=source)
    with outbox._locked(repo):
        if policy is None:
            policy = outbound.load_stored_policy()         # read under the lock, like every commit path
        if isinstance(hub, Path):
            _prepare_hub(hub, kb, repo)
        try:
            _load_held()
        except HeldListDamaged:
            return _fail(result, "held_list")
        if outbox.rekey_pending():
            raise OutboxError("a rekey did not finish: run reflect sync rekey")
        if outbox.signing_key() is None:
            raise OutboxError("this outbox has no signing key: run reflect sync init")      # before anything is fetched
        outbox_trust.load_trust()                          # a missing or damaged trust list stops here
        branch = f"{outbox.BRANCH_PREFIX}{outbox.host_id()}"
        result.old_head = outbox.git(repo, "rev-parse", "HEAD").stdout.strip()
        for attempt in range(RETRIES + 1):
            has_main = _hub_has_main(repo, hub)
            member = True                                  # may this machine write main? (not while main is judged below)
            if has_main:                                   # into quarantine: refs/sync/main moves only when the tip is accepted
                if _transfer(repo, "fetch", hub, f"+refs/heads/main:{QUARANTINE}").returncode != 0:
                    _drop_quarantine(repo)
                    return _fail(result, "fetch")
            else:
                _drop_quarantine(repo)                     # the hub has no main now: nothing is left to look at
            if _transfer(repo, "fetch", hub, f"+refs/heads/host/*:{HOSTS_QUARANTINE}/*").returncode != 0:
                _drop_quarantine(repo)
                return _fail(result, "fetch")              # the other machines' host files, as data only: never merged
            if not _within_caps(repo):
                _drop_quarantine(repo)
                return _fail(result, "too_big")            # fail closed: nothing was judged, merged or changed
            outbox._update_state(pulls=1)
            if from_remote:
                _see_previous_hub_machines(repo)
            for name in _quarantined(repo):                # the host branches pass the same caps as main: only now are they kept
                if name.startswith(HOSTS_QUARANTINE + "/"):
                    git(repo, "update-ref", f"{outbox_trust.HOST_REFS}/{name[len(HOSTS_QUARANTINE) + 1:]}", name)
                    git(repo, "update-ref", "-d", name)
            if not has_main and outbox_trust.accepted_main() is not None:
                # a machine that accepted a main before does not take a missing one for "first machine": it is a rewrite
                if (sent := _send(repo, hub, "HEAD", f"refs/heads/{branch}", policy, scan, result)) != "sent":
                    return _fail(result, "push_refused" if sent == "refused" else "push")
                result.tip_reason = "no_main"
                return _fail(result, "untrusted_tip")
            if not outbox_merge.recover(repo):                     # a crashed run's merge or stuck mark goes first
                return _fail(result, "cleanup")
            if not _catch_up_own_branch(repo, branch, policy, scan, result):
                return _fail(result, "error")
            if has_main:
                tip = outbox_trust.judge_tip(repo, QUARANTINE)
                result.tip_host, result.tip_fingerprint, result.tip_reason = tip.host, tip.fingerprint, tip.reason
                if not tip.trusted:                        # take nothing, publish nothing to main; the own branch may go
                    if (sent := _send(repo, hub, "HEAD", f"refs/heads/{branch}", policy, scan, result)) != "sent":
                        return _fail(result, "push_refused" if sent == "refused" else "push")
                    return _fail(result, "untrusted_tip")
                member = tip.member
                accepted = outbox_trust.accepted_main()
                git(repo, "update-ref", "refs/sync/main", accepted if tip.nothing_new and accepted else tip.sha)   # accepted now (behind: the accepted one)
                _retake_if_policy_changed(repo, policy, scan)

                unrelated = git(repo, "merge-base", "HEAD", "refs/sync/main", check=False).returncode != 0
                if (tip.reclaimed or unrelated) and outbox_trust.tree_seen_before(repo, "refs/sync/main"):
                    _record_reclaimed_main(repo, "refs/sync/main")     # its content is what this machine had: only its history is added
                else:
                    merged = outbox_merge.merge_ref(repo, "refs/sync/main", policy=policy, scan=scan,
                                                  before_commit=_remember(repo, result))
                    if not merged.ok:
                        return _fail(result, merged.reason or "error")
                    result.conflicts += merged.conflicts
                    result.false_conflicts += merged.false_conflicts
                    result.kept_edit += merged.kept_edit
                outbox_trust.advance_accepted(repo, tip.sha)       # main moves forward from here
            if (sent := _send(repo, hub, "HEAD", f"refs/heads/{branch}", policy, scan, result)) != "sent":
                return _fail(result, "push_refused" if sent == "refused" else "push")     # a secret was about to leave: nothing went
            publish = _publish_commit(repo, has_main) if member else None
            if not member:                                 # its key is not part of main yet: only the branch goes
                result.unconfirmed = True
                break
            if publish is None:
                result.pushed = True
                break
            sha = git(repo, "rev-parse", publish).stdout.strip()
            if not outbox_trust.own_commit_signed(repo, sha):
                return _fail(result, "unsigned_tip")       # a commit the receivers would refuse is never pushed to main
            if _send(repo, hub, publish, "refs/heads/main", policy, scan, result) == "sent":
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
        if not from_remote and config.get("hub") != str(hub):
            config["hub"] = str(hub)
            outbox._write_state(outbox.sync_dir() / "config.json", json.dumps(config))
    return result
