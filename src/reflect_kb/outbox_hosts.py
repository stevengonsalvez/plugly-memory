"""Host files and the owner's commands: confirm (pin) a machine, revoke it, give this machine a new key (slice 4a).

The rules they serve are in outbox_trust. Every command is a signed commit first and this machine's trust list second,
so a run that failed halfway is finished by running it again."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reflect_kb import outbound, outbox
from reflect_kb.outbox import OutboxError, git
from reflect_kb.outbox_trust import (
    CONFIRM_KEY, HOST_REFS, HOSTS_DIR, MAX_HOST_FILES, REVOKE_KEY, TrustError, TrustState, _exists, trust_folder, _is_ancestor,
    PUSHED_REFS, _rev_list, save_trust, _seen_hosts, _trust_path, commit_signers, _trailers, _writers, accepted_main, ensure_key, load_trust, own_fingerprint, start_trust_list,
    parse_host_file, public_key, trust_state,
)


class PendingDecisionsError(TrustError):
    """A trust or revoke decision of this machine was not published yet: after a rekey nobody would ever get it."""


def _rekey_journal() -> Path:
    return outbox.sync_dir() / "rekey.json"


def _unpublished_decisions(repo: Path) -> list[str]:
    """Commits on this branch with a Sync-Confirm or Sync-Revoke line that neither the hub's copy of this machine's branch (what
    it pushed) nor the main it accepted has."""
    revs = ["HEAD"]
    for ref in (f"{PUSHED_REFS}/{outbox.host_id()}", accepted_main() if _try_accepted() else None):
        if ref and _exists(repo, ref):
            revs.append(f"^{ref}")
    return _rev_list(repo, revs, "-E", f"--grep=^({CONFIRM_KEY}|{REVOKE_KEY}): ")


def _try_accepted() -> bool:
    try:
        return accepted_main() is not None
    except OutboxError:
        return False


def rekey(repo: Path, *, anyway: bool = False) -> tuple[str, str, str]:
    """A new key is a new machine: a new id, a new key and a new branch with one commit signed by the new key. Its tree is this
    machine's current tree (notes not yet shared stay) and its parent is the last accepted main (the shared root when there is
    none), so no commit of the old key is below it. The old id and branch stay as they are: the owner trusts the new id and
    revokes the old one. A lost trust list is the same: it starts again with an empty list. Refused while a trust or revoke
    decision of this machine is unpublished (run sync now first; anyway skips that). The steps are written to a journal first, so
    a run that stopped can be run again: it finishes the same rotation (the same new id, the same old id) and never starts
    another. Caller holds the outbox lock. Returns (old id, new id, new fingerprint)."""
    journal = _rekey_journal()
    state = outbox._read_json(journal, None)
    if not (isinstance(state, dict) and all(isinstance(state.get(k), str) for k in ("old_id", "old_fp", "new_id", "parent"))):
        try:
            accepted, lost = accepted_main(), False
        except OutboxError:                                    # a lost trust list: this machine starts again as a new one
            accepted, lost = None, True
        if not anyway and _unpublished_decisions(repo):
            raise PendingDecisionsError("a trust or revoke decision of this machine has not been published: run reflect sync now first "
                                        "(or rekey with --anyway, and repeat the decision from the new machine)")
        old_fp = own_fingerprint()
        state = {
            "old_id": outbox.host_id(), "old_fp": old_fp, "new_id": secrets.token_hex(8), "lost": lost,
            "parent": accepted if accepted and _exists(repo, accepted) else git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.split()[0],
            "revoked": {fp: h for signer, h, fp, _s in _trailers(repo, ["HEAD"])[1] if signer == old_fp},    # #104: kept as advice
        }
        outbox._write_state(journal, json.dumps(state))
    old_id, old_fp, new_id = state["old_id"], state["old_fp"], state["new_id"]
    outbox._REKEYING = True
    try:
        folder = trust_folder()
        aside = folder / ("old-" + re.sub(r"[^A-Za-z0-9]", "_", old_fp[len("SHA256:"):])[:12])
        host_file = outbox.sync_dir() / "host-id"
        if (folder / "key").exists() and own_fingerprint() == old_fp:                     # each step checks first, so a rerun skips what is done
            aside.mkdir(mode=0o700, exist_ok=True)
            for name in ("key", "key.pub"):
                if (folder / name).exists():
                    (folder / name).replace(aside / name)
        if host_file.exists() and host_file.read_text(encoding="utf-8").strip() == old_id:
            host_file.replace(outbox.sync_dir() / f"host-id.{old_id}")
        if not host_file.exists():
            outbox._write_state(host_file, new_id + "\n")
        if outbox.host_id() != new_id:
            raise OutboxError("this machine's id is not the one the rekey made: nothing was changed further")
        ensure_key(new_id)
        if state.get("lost") and not state.get("trust_made"):
            try:
                load_trust()
            except OutboxError:                                # still unreadable: the damaged file is set aside, then a new empty list
                damaged = _trust_path()
                if damaged.exists():
                    damaged.replace(damaged.with_name(f"trust.json.damaged-{old_id}"))
                start_trust_list()                             # empty: nothing is trusted until the owner types a fingerprint
            state["trust_made"] = True                         # a rerun never empties a list this rekey already made
            outbox._write_state(journal, json.dumps(state))
        if state.get("revoked"):                               # not trust: only a warning when a key it revoked comes back (see confirm_host)
            data = load_trust()
            data["advisory"] = {**data.get("advisory", {}), **state["revoked"]}
            save_trust(data)
        branch = f"{outbox.BRANCH_PREFIX}{new_id}"
        if not _exists(repo, f"refs/heads/{branch}"):
            rel = f"{HOSTS_DIR}/{new_id}.yaml"
            scratch = outbox.sync_dir() / "rekey.index"
            env = {"GIT_INDEX_FILE": str(scratch)}
            try:
                git(repo, "read-tree", "HEAD", env=env)
                blob = git(repo, "hash-object", "-w", "--stdin", input=yaml.safe_dump({"id": new_id, "key": public_key()}, sort_keys=True).encode(),
                           env=env).stdout.strip()
                git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}", env=env)
                tree = git(repo, "write-tree", env=env).stdout.strip()
            finally:
                scratch.unlink(missing_ok=True)
            sha = git(repo, "commit-tree", "-S", tree, "-p", state["parent"], "-m", "sync: new key").stdout.strip()
            git(repo, "update-ref", f"refs/heads/{branch}", sha)
            outbox._update_state(commits=1)
        git(repo, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        git(repo, "reset", "-q", "--hard", "HEAD")
        result = (old_id, new_id, own_fingerprint())
        journal.unlink(missing_ok=True)
    finally:
        outbox._REKEYING = False
    return result


def stage_host_file(repo: Path) -> str | None:
    """Write this machine's own host file into the outbox and stage it; its path, or None when it is already there."""
    host = outbox.host_id()
    rel = f"{HOSTS_DIR}/{host}.yaml"
    text = yaml.safe_dump({"id": host, "key": public_key()}, sort_keys=True)
    with contextlib.suppress(OSError):
        if (repo / rel).read_text(encoding="utf-8") == text:
            return None
        if (info := parse_host_file(rel, (repo / rel).read_text(encoding="utf-8"))) and info["status"] == "retired":
            return None                                        # this machine left: its file is not made active again
    (repo / HOSTS_DIR).mkdir(exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    git(repo, "add", "--", rel)
    return rel


def commit_host_file(repo: Path) -> bool:
    """Commit this machine's own host file (signed) when it is missing or changed. Caller holds the outbox lock."""
    rel = stage_host_file(repo)
    if rel is None:
        return False
    git(repo, "commit", "-q", "-m", "sync: host key", "--", rel)
    outbox._update_state(commits=1)
    return True


def host_reason(repo: Path, status: str, mode: str, path: str) -> str | None:
    """Why an incoming host file may not be taken (this machine keeps its own), or None: host files only grow, this
    machine's own is never replaced, and one that is not well formed is not taken."""
    if status == "D":
        return "host_removed"
    if mode not in ("100644", "100755"):
        return "not_a_regular_file"
    if path == f"{HOSTS_DIR}/{outbox.host_id()}.yaml":
        return "host_file"
    text, _why = outbound.read_capped(repo / path)
    return "host_file" if text is None or parse_host_file(path, text) is None else None


# ---------------------------------------------------------------------------
# Hosts, confirming, revoking
# ---------------------------------------------------------------------------


def host_rows(repo: Path) -> list[dict]:
    """Every host file this machine has seen, with its state: "this machine", "trusted", "pending" (new), "changed"
    (another key of this id is trusted), "two keys" (the id has two keys, so neither counts) or "revoked"."""
    state = trust_state(repo, ["refs/sync/main"])
    own, me = outbox.host_id(), own_fingerprint()
    two = state.two_keys_shown | {h for h, n in Counter(state.ok.values()).items() if n > 1}   # a list pinned before the rule too
    rows = []
    for (host, fp), (info, _text) in sorted(_seen_hosts(repo, ("HEAD", "refs/sync/main") if _exists(repo, "refs/sync/main") else ("HEAD",)).items()):
        if host == own:
            status = "this machine" if fp == me else "changed"
        elif fp in state.revoked:
            status = "revoked"
        elif host in two:
            status = "two keys"
        elif fp in state.ok:
            status = "trusted"
        else:
            status = "pending"
        rows.append({"id": host, "fingerprint": fp, "state": status, "retired": info["status"] == "retired"})
    return rows[:MAX_HOST_FILES]


def _reset(repo: Path) -> None:
    with contextlib.suppress(OutboxError):
        git(repo, "reset", "-q", "--hard", "HEAD", check=False)


class AdvisoryError(TrustError):
    """The machine to pin carries commits signed by a key this machine revoked before it got a new key (#104)."""

    def __init__(self, machines: list[str]):
        super().__init__("this machine revoked " + ", ".join(machines) + " before it got a new key, and what you are pinning "
                         "carries commits signed by that key. Pin it only if you are sure; it needs a second confirmation")
        self.machines = machines


def confirm_host(repo: Path, host: str, typed: str, *, again: bool = False) -> str:
    """The owner pins another machine's key: the typed fingerprint must equal the one in a host file seen here. First a
    signed "Sync-Confirm" commit (it carries the host file, so main names the key), then this machine's list; a re-run
    after a failure in between completes it. A revoked key stays revoked. Caller holds the lock."""
    if not outbox.HOST_ID_RE.fullmatch(host):
        raise TrustError("that is not a machine id")
    if host == outbox.host_id():
        raise TrustError("this machine is already trusted")
    seen = _seen_hosts(repo, ("HEAD", "refs/sync/main") if _exists(repo, "refs/sync/main") else ("HEAD",))
    row = next(((info, text) for (h, fp), (info, text) in seen.items() if h == host and fp == typed.strip()), None)
    if row is None:
        if not any(h == host for h, _fp in seen):
            raise TrustError("no host file for that machine has arrived here: run reflect sync now first")
        raise TrustError("the fingerprint typed does not match: nothing was confirmed")
    info, text = row
    fp = info["fingerprint"]
    state = trust_state(repo, ["refs/sync/main"])
    if fp in state.revoked:
        raise TrustError("that key was revoked and stays revoked everywhere: on that machine run reflect sync rekey, "
                         "then confirm the new key")
    if any(h == host and k != fp for k, h in {**state.ok, **state.revoked}.items()):
        raise TrustError("that machine id already has a trusted or revoked key, and a new key is a new machine: on that "
                         "machine run reflect sync rekey, then confirm the new id")
    data = load_trust()
    if fp in data["confirmed"]:
        raise TrustError("that machine is already confirmed here")
    if data.get("advisory") and not again:
        refs = [r for r in (f"{HOST_REFS}/{host}", "refs/sync/main", "refs/sync/quarantine/main") if _exists(repo, r)]
        if refs:
            signers = commit_signers(repo, _rev_list(repo, [*refs, "^HEAD"]))
            if hit := sorted({data["advisory"][k] for k in signers.values() if k in data["advisory"]}):
                raise AdvisoryError(hit)
    if (own_fingerprint(), host, fp) not in [t[:3] for t in _trailers(repo, ["HEAD"])[0]]:
        try:
            rel = f"{HOSTS_DIR}/{host}.yaml"
            if not ((repo / rel).exists() and (repo / rel).read_text(encoding="utf-8") == text):
                (repo / HOSTS_DIR).mkdir(exist_ok=True)
                (repo / rel).write_text(text, encoding="utf-8")
                git(repo, "add", "--", rel)
            git(repo, "commit", "-q", "--allow-empty", "-m", "sync: confirm a machine", "-m", f"{CONFIRM_KEY}: {host} {fp}")
            outbox._update_state(commits=1)
        except BaseException:
            _reset(repo)
            raise
    data["confirmed"][fp] = host
    save_trust(data)
    return fp


class DependantsError(TrustError):
    """Revoking would drop machines that are trusted only through the revoked one."""

    def __init__(self, dependants: list[str]):
        super().__init__("these machines are trusted only through that machine and would drop to pending: "
                         + ", ".join(dependants) + ". Pin each first with reflect sync trust <id>, or run again with --anyway")
        self.dependants = dependants


@dataclass
class Revoked:
    dropped: int = 0
    kept: dict[str, int] = field(default_factory=dict)         # host id -> notes it added that another trusted machine edited since
    dependants: list[str] = field(default_factory=list)
    closed_main: bool = False                                  # the revoked key signed main's tip: main stays closed


def revoke_host(repo: Path, host: str, *, drop_notes: bool = False, anyway: bool = False) -> Revoked:
    """Stop trusting a machine's keys, for good. First a signed "Sync-Revoke" commit (every machine that trusts this
    one follows it) with the host file marked retired, then the removal when asked, then this machine's list; a re-run
    after a failure completes it. With drop_notes the notes whose FIRST adding commit one of its keys signed are
    removed, except those another trusted machine wrote last. Caller holds the lock."""
    if not outbox.HOST_ID_RE.fullmatch(host):
        raise TrustError("that is not a machine id")
    me = own_fingerprint()
    if host == outbox.host_id():
        raise TrustError("this machine cannot revoke itself: use another machine")
    has_main = _exists(repo, "refs/sync/main")
    state = trust_state(repo, ["refs/sync/main"])
    confirms, _revokes = _trailers(repo, ["HEAD", *(["refs/sync/main"] if has_main else [])])
    keys = {fp for fp, owner in {**state.revoked, **state.ok}.items() if owner == host}
    keys |= {fp for (h, fp) in _seen_hosts(repo, ("HEAD", "refs/sync/main") if has_main else ("HEAD",)) if h == host}
    keys |= {fp for _s, h, fp, _sha in confirms if h == host}
    keys.discard(me)
    if not keys:
        raise TrustError("no such machine is known here")
    after = trust_state(repo, ["refs/sync/main"], also_revoked={fp: host for fp in keys})
    dependants = sorted({owner for fp, owner in state.ok.items() if fp not in after.ok and fp not in keys})
    if dependants and not anyway:
        raise DependantsError(dependants)
    result = Revoked(dependants=dependants)
    held = "refs/sync/quarantine/main"                  # the hub's main when it was not accepted: only the warning below looks at it
    if has_main or _exists(repo, held):
        tip_ref = held if _exists(repo, held) else "refs/sync/main"
        tip, accepted = git(repo, "rev-parse", f"{tip_ref}^{{commit}}").stdout.strip(), accepted_main()
        old_news = accepted is not None and _exists(repo, accepted) and (tip == accepted or _is_ancestor(repo, tip, accepted))
        result.closed_main = not old_news and commit_signers(repo, [tip]).get(tip) in keys
    try:
        _commit_revoke(repo, host, keys, me)
        if drop_notes:
            result.dropped, result.kept = _drop_added_by(repo, keys, state)
    except BaseException:
        _reset(repo)
        raise
    data = load_trust()
    data["revoked"].update(state.revoked)                      # what this machine followed stays, whoever revoked it
    for fp in keys:
        data["confirmed"].pop(fp, None)
        data["revoked"][fp] = host
    save_trust(data)
    return result


def _commit_revoke(repo: Path, host: str, keys: set[str], me: str) -> None:
    done = {fp for signer, h, fp, _s in _trailers(repo, ["HEAD"])[1] if signer == me and h == host}
    rel = f"{HOSTS_DIR}/{host}.yaml"
    text, _why = outbound.read_capped(repo / rel)
    info = parse_host_file(rel, text) if text is not None else None
    retire = info is not None and info["status"] != "retired"
    todo = sorted(keys - done)
    if not retire and not todo:
        return
    if retire and info is not None:
        (repo / rel).write_text(yaml.safe_dump({"id": host, "key": info["key"], "status": "retired"}, sort_keys=True), encoding="utf-8")
        git(repo, "add", "--", rel)
    git(repo, "commit", "-q", "--allow-empty", "-m", "sync: revoke a machine", "-m",
        "\n".join(f"{REVOKE_KEY}: {host} {fp}" for fp in todo) or "no new key")
    outbox._update_state(commits=1)


def _drop_added_by(repo: Path, keys: set[str], state: TrustState) -> tuple[int, dict[str, int]]:
    """Remove the notes whose first adding commit one of these keys signed, unless another trusted key wrote them last
    (that machine's work stays; the count per machine is returned)."""
    from reflect_kb import outbox_merge

    adds, last = _writers(repo)
    in_head = set(git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").stdout.split("\0")) - {""}
    wanted = {p: s for p, s in adds.items() if p in in_head and not outbox_merge._unsafe_name(p)
              and (outbound.classify(p) in ("note", "sidecar") or outbox_merge._is_record(p))}
    signers = commit_signers(repo, sorted(set(wanted.values()) | {last[p] for p in wanted if p in last}))
    mine = {p for p, s in wanted.items() if signers.get(s) in keys}
    kept: dict[str, int] = {}
    for p in sorted(mine):
        later = signers.get(last.get(p, ""))
        if later is not None and later not in keys and later in state.ok:
            mine.discard(p)
            kept[state.ok[later]] = kept.get(state.ok[later], 0) + (outbound.classify(p) == "note")
    side = outbound.SIDECAR_SUFFIX
    mine |= {p[: -len(".md")] + side for p in list(mine) if outbound.classify(p) == "note" and p[: -len(".md")] + side in in_head}
    if not mine:
        return 0, kept
    git(repo, "rm", "-q", "-f", "--ignore-unmatch", "--", *sorted(mine))
    git(repo, "commit", "-q", "-m", "sync: drop what a revoked machine added")
    outbox._update_state(commits=1)
    return len(mine), kept
