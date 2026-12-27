"""Signing and trust (slice 4a): who a machine takes notes from.

Every commit a machine makes in its outbox is signed with that machine's own ssh key (made by sync init, kept
private in the state dir, never in the outbox). hosts/<id>.yaml in the outbox names a machine's id and public key.

A machine takes a note only when every commit that touched it is signed by a key it trusts. A key is trusted when:
- it is this machine's own;
- the owner confirmed it here (reflect sync trust, typed in a terminal: trust.json); or
- a machine that is already trusted signed a commit with the trailer "Sync-Confirm: <id> <fingerprint>" (the
  owner confirmed it there). A key this machine revoked is never trusted again, and its confirmations count for nothing.
A host file that arrives is only data: a new one is "pending", a changed key for a trusted id is "changed"; neither
is trusted until confirmed. A path whose commits are not all trusted is not taken and is held back like any other
refusal (reason untrusted_signature), and is taken later when the key becomes trusted.

Trust is decided on the key fingerprint, never on the author field. This module runs only local git commands and
ssh-keygen; there is no network path.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

import yaml

from reflect_kb import outbound, outbox
from reflect_kb.outbox import OutboxError, git

UNTRUSTED = "untrusted_signature"
HOSTS_DIR = "hosts"
CONFIRM_KEY = "Sync-Confirm"
HOST_PATH = re.compile(r"hosts/([0-9a-f]{16})\.yaml")
FP_RE = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CONFIRM_LINE = re.compile(CONFIRM_KEY + r": ([0-9a-f]{16}) (SHA256:[A-Za-z0-9+/]{43})")
MAX_HOST_FILE = 1024
MAX_HOST_FILES = 256
_BATCH = 100
_REGULAR = ("100644", "100755")
_ED25519 = struct.pack(">I", 11) + b"ssh-ed25519"


class TrustError(OutboxError):
    """A trust command was refused (an unknown machine, a fingerprint that does not match, this machine itself)."""


# ---------------------------------------------------------------------------
# This machine's key
# ---------------------------------------------------------------------------


def _folder() -> Path:
    return outbox.sync_dir() / outbox.SIGNING_DIR


def fingerprint(public: str, *, comment: bool = False) -> str | None:
    """SHA256 fingerprint of an ssh-ed25519 public key line, as ssh-keygen prints it; None for anything else."""
    parts = public.split()
    if len(parts) < 2 or (len(parts) > 2 and not comment) or parts[0] != "ssh-ed25519":
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return None
    if len(blob) != len(_ED25519) + 4 + 32 or not blob.startswith(_ED25519):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def _ssh_keygen(*args: str) -> subprocess.CompletedProcess[str]:
    binary = shutil.which("ssh-keygen")
    if binary is None:
        raise OutboxError("ssh-keygen is not installed: it is needed to sign what this machine shares")
    try:
        return subprocess.run([binary, *args], capture_output=True, text=True, timeout=30, check=False,
                              env={k: v for k, v in outbox._git_env().items()})
    except (OSError, subprocess.SubprocessError) as exc:
        raise OutboxError("ssh-keygen could not run") from exc


MIN_GIT = (2, 34)                                             # the first git that signs with an ssh key


def git_can_sign() -> bool:
    """Is the installed git new enough to sign and check commits with an ssh key?"""
    binary = shutil.which("git")
    if binary is None:
        return False
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    found = re.match(r"git version (\d+)\.(\d+)", out)
    return found is not None and (int(found[1]), int(found[2])) >= MIN_GIT


def ensure_key(host: str) -> None:
    """Make this machine's signing key once (ed25519, no passphrase, 0600, in a 0700 folder); keep it for good."""
    if not git_can_sign():
        raise OutboxError("signing needs git 2.34 or newer (it signs and checks commits with an ssh key)")
    folder = outbox._private_dir(_folder())
    key, pub = folder / "key", folder / "key.pub"
    if not key.exists():
        if _ssh_keygen("-q", "-t", "ed25519", "-N", "", "-C", f"reflect-sync-{host}", "-f", str(key)).returncode != 0:
            raise OutboxError("ssh-keygen could not make the signing key")
    key.chmod(0o600)
    if not pub.is_file():
        done = _ssh_keygen("-y", "-f", str(key))
        if done.returncode != 0:
            raise OutboxError("the signing key is damaged")
        pub.write_text(done.stdout, encoding="utf-8")
    if fingerprint(public_key()) is None:
        raise OutboxError("the signing key is damaged")
    signers = folder / "allowed-signers"                      # git needs the file; it stays empty (trust is decided here)
    if not signers.exists():
        signers.write_text("", encoding="utf-8")


def public_key() -> str:
    try:
        text = (_folder() / "key.pub").read_text(encoding="utf-8")
    except OSError as exc:
        raise OutboxError("this machine has no signing key: run reflect sync init") from exc
    return " ".join(text.split()[:2])


def own_fingerprint() -> str:
    fp = fingerprint(public_key())
    if fp is None:
        raise OutboxError("the signing key is damaged")
    return fp


def own_fingerprint_or_none() -> str | None:
    with contextlib.suppress(OutboxError):
        return own_fingerprint()
    return None


# ---------------------------------------------------------------------------
# Host files
# ---------------------------------------------------------------------------


def is_host_path(path: str) -> bool:
    return HOST_PATH.fullmatch(path) is not None


def host_file_text(host: str, public: str) -> str:
    return yaml.safe_dump({"id": host, "key": public}, sort_keys=True)


def parse_host_file(rel: str, text: str) -> dict[str, str] | None:
    """{id, key, fingerprint, status} of a well-formed host file, else None. The id must be the file's name."""
    found = HOST_PATH.fullmatch(rel)
    if found is None or len(text.encode("utf-8", "replace")) > MAX_HOST_FILE:
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict) or set(data) - {"id", "key", "status"} or data.get("id") != found[1]:
        return None
    key = data.get("key")
    status = data.get("status", "active")
    if not isinstance(key, str) or (fp := fingerprint(key)) is None or len(key.split()) != 2 or status not in ("active", "retired"):
        return None
    return {"id": found[1], "key": " ".join(key.split()), "fingerprint": fp, "status": status}


def stage_host_file(repo: Path) -> str | None:
    """Write this machine's own host file into the outbox and stage it; its path, or None when it is already there."""
    host = outbox.host_id()
    rel = f"{HOSTS_DIR}/{host}.yaml"
    text = host_file_text(host, public_key())
    path = repo / rel
    with contextlib.suppress(OSError):
        if path.read_text(encoding="utf-8") == text:
            return None
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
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


def host_reason(repo: Path, status: str, mode: str, path: str, in_old: bool, untrusted: bool) -> str | None:
    """Why an incoming host file may not be taken (this machine keeps its own copy), or None. Host files only
    grow: a removal is not taken; this machine's own file is never replaced; a file that is not well formed,
    or an existing one changed by a commit that is not trusted, is not taken."""
    if status == "D":
        return "host_removed"
    if mode not in _REGULAR:
        return "not_a_regular_file"
    if path == f"{HOSTS_DIR}/{outbox.host_id()}.yaml":
        return "host_file"
    text, _why = outbound.read_capped(repo / path)
    if text is None or parse_host_file(path, text) is None:
        return "host_file"
    if untrusted and in_old:
        return "host_file"
    return None


# ---------------------------------------------------------------------------
# The trust list (this machine's decisions)
# ---------------------------------------------------------------------------


def _trust_path() -> Path:
    return outbox.sync_dir() / "trust.json"


def load_trust() -> tuple[dict[str, str], dict[str, str]]:
    """(confirmed, revoked): fingerprint -> host id. A list that cannot be read stops the sync; it is never read as empty."""
    path = _trust_path()
    if not path.exists():
        return {}, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        parts = []
        for name in ("confirmed", "revoked"):
            mapping = data[name]
            if not isinstance(mapping, dict) or not all(
                    FP_RE.fullmatch(k) and isinstance(v, str) and outbox.HOST_ID_RE.fullmatch(v) for k, v in mapping.items()):
                raise ValueError(name)
            parts.append(dict(mapping))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OutboxError("the trust list is unreadable: no sync runs until it is restored") from exc
    return parts[0], parts[1]


def _save_trust(confirmed: dict[str, str], revoked: dict[str, str]) -> None:
    outbox._write_state(_trust_path(), json.dumps({"confirmed": confirmed, "revoked": revoked}, sort_keys=True))


# ---------------------------------------------------------------------------
# Reading signatures from the history (local git only)
# ---------------------------------------------------------------------------


def _verify_args() -> tuple[str, ...]:
    return ("-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={_folder() / 'allowed-signers'}")


def _rev_list(repo: Path, revs: list[str], *options: str, paths: list[str] | None = None) -> list[str]:
    args = ["rev-list", *options, *revs]
    if paths:
        args += ["--", *paths]
    out = git(repo, *args, check=False).stdout
    return [s for s in out.split("\n") if _SHA.fullmatch(s)]


def _sig_cache_path() -> Path:
    return outbox.sync_dir() / "signatures.json"


def _signers(repo: Path, shas: list[str]) -> dict[str, str]:
    """sha -> fingerprint of a VALID ssh signature. A commit that is unsigned, altered, signed by gpg or by
    anything git cannot check is not in the result. A valid signature never changes, so it is remembered."""
    cache = outbox._read_json(_sig_cache_path(), {})
    if not isinstance(cache, dict):
        cache = {}
    found = {s: cache[s] for s in shas if isinstance(cache.get(s), str) and FP_RE.fullmatch(cache[s])}
    todo = [s for s in shas if s not in found]
    grown = False
    for i in range(0, len(todo), _BATCH):
        chunk = todo[i:i + _BATCH]
        raw = git(repo, "log", "--no-walk=unsorted", "--format=%H%x00%G?%x00%GF", *chunk, check=False,
                  extra=_verify_args()).stdout
        for line in raw.split("\n"):
            parts = line.split("\0")
            if len(parts) == 3 and parts[0] in chunk and parts[1] in ("G", "U") and FP_RE.fullmatch(parts[2]):
                found[parts[0]] = cache[parts[0]] = parts[2]
                grown = True
    if grown:
        with contextlib.suppress(OSError, OutboxError):
            outbox._write_state(_sig_cache_path(), json.dumps(cache))
    return found


def _header(repo: Path, sha: str) -> tuple[str, list[str]]:
    """(tree, parents) of a commit, read from the header only."""
    tree, parents = "", []
    for line in git(repo, "cat-file", "commit", sha).stdout.split("\n"):
        if line.startswith("tree "):
            tree = line[5:]
        elif line.startswith("parent "):
            parents.append(line[7:])
        elif line.startswith("author "):
            break
    return tree, parents


def _names(repo: Path, *args: str) -> set[str]:
    return {p for p in git(repo, "diff-tree", "-r", "-z", "--no-renames", "--name-only", *args, check=False).stdout.split("\0") if p}


def _values(repo: Path, tree: str, paths: list[str]) -> dict[str, str]:
    """path -> "mode blob" of these paths in a tree; a path that is absent is not in the result."""
    found: dict[str, str] = {}
    for i in range(0, len(paths), 500):
        for entry in git(repo, "ls-tree", "-r", "-z", tree, "--", *paths[i:i + 500], check=False).stdout.split("\0"):
            meta, _, name = entry.partition("\t")
            if name:
                found[name] = " ".join(meta.split()[:1] + meta.split()[2:3])
    return found


def _merge_wrote(repo: Path, sha: str, want: set[str] | None) -> list[str]:
    """The paths a merge commit itself wrote, as opposed to took from a parent.

    Its tree r against its parents p1, p2 and their one merge base b: a path that differs from both parents was
    written; one that equals p1 was written when p2 differs from it and b is not p2 (the merge dropped the change p2
    made, or chose a side); the same the other way round; one that equals a parent that made the change since b was
    not written (an ordinary merge). An absent path is a value. More than two parents, or not exactly one merge
    base: every path that differs from a parent counts as written."""
    tree, parents = _header(repo, sha)
    changed = set().union(*(_names(repo, p, sha) for p in parents)) if parents else set()
    if want is not None:
        changed &= want
    if not changed:
        return []
    bases = git(repo, "merge-base", "--all", *parents, check=False).stdout.split() if len(parents) == 2 else []
    if len(parents) != 2 or len(bases) != 1:
        return sorted(changed)
    names = sorted(changed)
    result = _values(repo, tree, names)
    first = _values(repo, _header(repo, parents[0])[0], names)
    second = _values(repo, _header(repo, parents[1])[0], names)
    base = _values(repo, _header(repo, bases[0])[0], names)
    written = []
    for name in names:
        r, a, b, root = result.get(name), first.get(name), second.get(name), base.get(name)
        if r != a and r != b:
            written.append(name)
        elif r == a and root != b:
            written.append(name)
        elif r == b and root != a:
            written.append(name)
    return written


def _authored(repo: Path, sha: str, want: set[str] | None = None) -> list[str]:
    """The paths a commit itself wrote (see _merge_wrote for a merge)."""
    if len(_header(repo, sha)[1]) > 1:
        return _merge_wrote(repo, sha, want)
    out = git(repo, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", "--name-only", "--root", sha,
              check=False).stdout
    return [p for p in out.split("\0") if p]


def _exists(repo: Path, ref: str) -> bool:
    return git(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False).returncode == 0


def _confirmations(repo: Path, revs: list[str]) -> list[tuple[str, str, str]]:
    """(signer fingerprint, id, fingerprint) of every valid signed commit that carries a Sync-Confirm trailer."""
    shas = _rev_list(repo, revs, f"--grep=^{CONFIRM_KEY}: ")
    signers = _signers(repo, shas)
    found = []
    for sha in shas:
        if sha not in signers:
            continue
        message = git(repo, "cat-file", "commit", sha, check=False).stdout.partition("\n\n")[2]
        for line in message.rstrip("\n").rsplit("\n\n", 1)[-1].split("\n"):      # the trailer block: the last paragraph
            if (m := _CONFIRM_LINE.fullmatch(line)):
                found.append((signers[sha], m[1], m[2]))
    return found


def trusted(repo: Path, extra_revs: list[str] | None = None) -> dict[str, str]:
    """fingerprint -> host id of every key this machine trusts, looking at HEAD and extra_revs for confirmations."""
    confirmed, revoked = load_trust()
    own = own_fingerprint()
    ok = {fp: hid for fp, hid in confirmed.items() if fp not in revoked}
    ok[own] = outbox.host_id()
    revs = ["HEAD", *[r for r in (extra_revs or []) if _exists(repo, r)]]
    confirms = _confirmations(repo, revs)
    grown = True
    while grown:                                              # a confirmation counts only from a key trusted at that point
        grown = False
        for signer, host, fp in confirms:
            if signer in ok and ok[signer] != host and fp not in ok and fp not in revoked:
                ok[fp] = host
                grown = True
    return ok


def untrusted_paths(repo: Path, ref: str, paths: set[str]) -> dict[str, str]:
    """Which of these paths were ever written by a commit in the history of ref that is not signed by a key this
    machine trusts, each with the reason. The whole history of each path counts, not only what is new: a clean
    merge by a trusted machine does not make an earlier untrusted edit trusted."""
    if not paths:
        return {}
    ok = trusted(repo, [ref])
    shas: list[str] = []
    ordered = sorted(paths)
    for i in range(0, len(ordered), 500):                     # a bounded command line
        shas += _rev_list(repo, [ref], "--full-history", paths=ordered[i:i + 500])
    shas += _rev_list(repo, [ref], "--merges")                  # a merge can write a path without touching it in a path walk
    shas = list(dict.fromkeys(shas))
    signers = _signers(repo, shas)
    bad: dict[str, str] = {}
    for sha in shas:
        if signers.get(sha) in ok:
            continue
        bad.update({name: UNTRUSTED for name in _authored(repo, sha, paths) if name in paths})
    return bad


def contributed_by(repo: Path, fingerprints: set[str]) -> set[str]:
    """Every path a commit signed by one of these keys wrote, anywhere in this machine's history."""
    shas = _rev_list(repo, ["HEAD"])
    signers = _signers(repo, shas)
    out: set[str] = set()
    for sha in shas:
        if signers.get(sha) in fingerprints:
            out.update(_authored(repo, sha))
    return out


def source_host(repo: Path, rel: str, ok: dict[str, str] | None = None) -> str:
    """The machine that last wrote this path, named by the key that signed the commit; "unknown" when that key
    is not one this machine trusts. The author field is never read: any machine can write anything there."""
    shas = _rev_list(repo, ["HEAD"], "--no-merges", "-1", paths=[rel])
    if not shas:
        return "unknown"
    signer = _signers(repo, shas).get(shas[0])
    table = ok if ok is not None else trusted(repo)
    return table.get(signer or "", "unknown")


# ---------------------------------------------------------------------------
# Hosts, confirming, revoking
# ---------------------------------------------------------------------------


def host_rows(repo: Path) -> list[dict[str, Any]]:
    """Every host file in this machine's tree with its state: "this machine", "trusted", "pending" (new),
    "changed" (another key of this id is trusted), or "revoked"."""
    ok = trusted(repo)
    _confirmed, revoked = load_trust()
    own = outbox.host_id()
    names = [p for p in git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", HOSTS_DIR).stdout.split("\0") if p]
    rows = []
    for rel in sorted(names)[:MAX_HOST_FILES]:
        size = git(repo, "cat-file", "-s", f"HEAD:{rel}", check=False).stdout.strip()
        if not size.isdigit() or int(size) > MAX_HOST_FILE:
            continue
        info = parse_host_file(rel, git(repo, "cat-file", "blob", f"HEAD:{rel}", check=False).stdout)
        if info is None:
            continue
        fp = info["fingerprint"]
        if info["id"] == own:
            state = "this machine" if fp == own_fingerprint() else "changed"
        elif fp in revoked:
            state = "revoked"
        elif fp in ok:
            state = "trusted"
        elif info["id"] in ok.values():
            state = "changed"
        else:
            state = "pending"
        rows.append({"id": info["id"], "fingerprint": fp, "state": state, "retired": info["status"] == "retired"})
    return rows


def confirm_host(repo: Path, host: str, typed: str) -> str:
    """The owner confirms a pending or changed key: the typed fingerprint must equal the one in the host file.
    Records it here and commits a signed confirmation, so machines that trust this one can follow. Caller holds the lock."""
    if not outbox.HOST_ID_RE.fullmatch(host):
        raise TrustError("that is not a machine id")
    row = next((r for r in host_rows(repo) if r["id"] == host), None)
    if row is None:
        raise TrustError("no host file for that machine has arrived here: run reflect sync now first")
    if row["state"] in ("this machine", "trusted"):
        raise TrustError("that machine is already trusted")
    if typed.strip() != row["fingerprint"]:
        raise TrustError("the fingerprint typed does not match: nothing was confirmed")
    fp = row["fingerprint"]
    confirmed, revoked = load_trust()
    for old, owner in list(trusted(repo).items()):            # a new key for a machine replaces its old one
        if owner == host and old != fp:
            confirmed.pop(old, None)
            revoked[old] = host
    revoked.pop(fp, None)
    confirmed[fp] = host
    _save_trust(confirmed, revoked)
    git(repo, "commit", "-q", "--allow-empty", "-m", "sync: confirm a machine", "-m", f"{CONFIRM_KEY}: {host} {fp}")
    outbox._update_state(commits=1)
    return fp


def _mark_retired(repo: Path, host: str) -> None:
    """Say in the machine's host file that it is retired, in a signed commit, so the other machines see it. This
    changes nothing about what anyone trusts: only each owner's own revoke does."""
    rel = f"{HOSTS_DIR}/{host}.yaml"
    text, _why = outbound.read_capped(repo / rel)
    info = parse_host_file(rel, text) if text is not None else None
    if info is None or info["status"] == "retired":
        return
    (repo / rel).write_text(yaml.safe_dump({"id": host, "key": info["key"], "status": "retired"}, sort_keys=True), encoding="utf-8")
    git(repo, "add", "--", rel)
    git(repo, "commit", "-q", "-m", "sync: mark a machine retired", "--", rel)
    outbox._update_state(commits=1)


def revoke_host(repo: Path, host: str, *, drop_notes: bool = False) -> int:
    """Stop trusting a machine's keys here. With drop_notes also remove every note, sidecar and record any of its
    commits wrote (a note it started and another machine edited goes too: the first text was its). Returns
    the number of paths removed. The list is saved first; a failure after that leaves the machine revoked.
    Caller holds the lock."""
    if not outbox.HOST_ID_RE.fullmatch(host):
        raise TrustError("that is not a machine id")
    if host == outbox.host_id():
        raise TrustError("this machine cannot revoke itself: use another machine")
    ok = trusted(repo)
    keys = {fp for fp, owner in ok.items() if owner == host}
    keys |= {r["fingerprint"] for r in host_rows(repo) if r["id"] == host}
    if not keys:
        raise TrustError("no such machine is known here")
    confirmed, revoked = load_trust()
    for fp in keys:
        confirmed.pop(fp, None)
        revoked[fp] = host
    _save_trust(confirmed, revoked)
    _mark_retired(repo, host)
    if not drop_notes:
        return 0
    from reflect_kb import outbox_merge

    in_head = set(git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").stdout.split("\0")) - {""}
    mine = {p for p in contributed_by(repo, keys) & in_head
            if not outbox_merge._unsafe_name(p) and (outbound.classify(p) in ("note", "sidecar") or outbox_merge._is_record(p))}
    if not mine:
        return 0
    for path in sorted(mine):
        git(repo, "rm", "-q", "-f", "--", path)
    git(repo, "commit", "-q", "-m", "sync: drop what a revoked machine contributed")
    outbox._update_state(commits=1)
    return len(mine)
