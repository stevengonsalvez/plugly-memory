"""Signing and trust (slice 4a): whose main a machine will merge.

Every commit a machine makes in its outbox is signed with that machine's own ssh key (made by sync init, kept
private in the state dir, never in the outbox). hosts/<id>.yaml names a machine's id and public key.

The rule is about the last writer of main, not about the history of every path:
1. A machine merges main only when main's tip carries a valid ssh signature by a key it trusts. A signed tip fixes
   the whole tree and history under it, so nothing below needs checking. Otherwise it takes nothing, publishes
   nothing to main, and says who wrote the tip. Its own branch may still be pushed.
2. A machine writes main only when main does not exist yet, or when it trusts the tip and its own key is already in
   main: it signed an earlier commit there, or a trusted machine confirmed it. Until then it pushes its own branch.
3. A key is trusted when it is this machine's own, when the owner pinned it here (reflect sync trust: the
   fingerprint is typed in a terminal), or when a trusted machine confirmed it in a signed commit
   "Sync-Confirm: <id> <fingerprint>" and a host file names that id and key, this machine's own id is not the one
   named, the id is not revoked here and has no other key already.
4. A revoke is also a signed commit "Sync-Revoke: <id> <fingerprint>"; machines that trust its signer follow it. The
   revokes in the incoming history are read before the tip is judged.

Trust is decided on the key fingerprint, never on the author field. Only ssh signatures are read: gpg and gpgsm are
never started. A git command that fails while checking stops the sync. No network path.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import secrets
import shutil
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reflect_kb import outbound, outbox
from reflect_kb.outbox import OutboxError, git

HOSTS_DIR = "hosts"
CONFIRM_KEY = "Sync-Confirm"
REVOKE_KEY = "Sync-Revoke"
HOST_PATH = re.compile(r"hosts/([0-9a-f]{16})\.yaml")
FP_RE = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TRAILER = re.compile(r"(Sync-Confirm|Sync-Revoke): ([0-9a-f]{16}) (SHA256:[A-Za-z0-9+/]{43})")
MAX_HOST_FILE = 1024
MAX_HOST_FILES = 256
MIN_GIT = (2, 34)                                             # the first git that signs with an ssh key
_BATCH = 100
_REGULAR = ("100644", "100755")
_ED25519 = struct.pack(">I", 11) + b"ssh-ed25519"
HOST_REFS = "refs/sync/hosts"                                 # other machines' branches, fetched as data only


class TrustError(OutboxError):
    """A trust command was refused (an unknown machine, a fingerprint that does not match, this machine itself)."""


# ---------------------------------------------------------------------------
# This machine's key
# ---------------------------------------------------------------------------


def _folder() -> Path:
    return outbox.sync_dir() / outbox.SIGNING_DIR


def fingerprint(public: str) -> str | None:
    """SHA256 fingerprint of an ssh-ed25519 public key line (any comment is ignored), as ssh-keygen prints it."""
    parts = public.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return None
    if len(blob) != len(_ED25519) + 4 + 32 or not blob.startswith(_ED25519):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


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


def _ssh_keygen(*args: str) -> subprocess.CompletedProcess[str]:
    binary = shutil.which("ssh-keygen")
    if binary is None:
        raise OutboxError("ssh-keygen is not installed: it is needed to sign what this machine shares")
    try:
        return subprocess.run([binary, *args], capture_output=True, text=True, timeout=30, check=False,
                              env=outbox._git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise OutboxError("ssh-keygen could not run") from exc


def ensure_key(host: str) -> None:
    """Make this machine's signing key and its (empty) trust list once; keep them for good. The key is ed25519,
    has no passphrase, is mode 0600 and lives in a 0700 folder."""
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
    if not _trust_path().exists():                            # from now on a missing list is damage, never "empty"
        _save_trust({}, {})


def rekey(repo: Path) -> str:
    """Give this machine a new signing key (the old pair is moved aside, never deleted) and commit its host file with
    the new key. A revoked key stays revoked everywhere: this is how a machine comes back. The new key is not part of
    main until a machine that is trusted confirms it. Caller holds the outbox lock. Returns the new fingerprint."""
    folder = _folder()
    old = own_fingerprint()
    aside = folder / ("old-" + old[len("SHA256:"):][:12].replace("/", "_").replace("+", "-"))
    aside.mkdir(mode=0o700, exist_ok=True)
    for name in ("key", "key.pub"):
        (folder / name).replace(aside / name)
    ensure_key(outbox.host_id())
    commit_host_file(repo)
    return own_fingerprint()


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
    if not isinstance(key, str) or len(key.split()) != 2 or (fp := fingerprint(key)) is None or status not in ("active", "retired"):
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


def host_reason(repo: Path, status: str, mode: str, path: str) -> str | None:
    """Why an incoming host file may not be taken (this machine keeps its own copy), or None. Host files only
    grow: a removal is not taken; this machine's own file is never replaced; a file that is not well formed is not taken."""
    if status == "D":
        return "host_removed"
    if mode not in _REGULAR:
        return "not_a_regular_file"
    if path == f"{HOSTS_DIR}/{outbox.host_id()}.yaml":
        return "host_file"
    text, _why = outbound.read_capped(repo / path)
    if text is None or parse_host_file(path, text) is None:
        return "host_file"
    return None


# ---------------------------------------------------------------------------
# The trust list (this machine's own decisions)
# ---------------------------------------------------------------------------


def _trust_path() -> Path:
    return outbox.sync_dir() / "trust.json"


def _read_trust() -> dict[str, dict[str, str]]:
    """The trust list: pinned ("confirmed"), revoked, and kept (passed-on revokes the owner decided to ignore), each
    fingerprint -> host id. A list that is missing or cannot be read stops the sync: it is never read as empty,
    because that would trust again a machine that was revoked."""
    try:
        data = json.loads(_trust_path().read_text(encoding="utf-8"))
        parts = {}
        for name in ("confirmed", "revoked", "kept"):
            mapping = data.get(name, {}) if name == "kept" else data[name]
            if not isinstance(mapping, dict) or not all(
                    FP_RE.fullmatch(k) and isinstance(v, str) and outbox.HOST_ID_RE.fullmatch(v) for k, v in mapping.items()):
                raise ValueError(name)
            parts[name] = dict(mapping)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise OutboxError("the trust list is missing or unreadable: no sync runs until it is restored "
                          "(reflect sync init makes a new one; machines must then be confirmed again)") from exc
    return parts


def load_trust() -> tuple[dict[str, str], dict[str, str]]:
    """(pinned, revoked): fingerprint -> host id."""
    parts = _read_trust()
    return parts["confirmed"], parts["revoked"]


def _save_trust(confirmed: dict[str, str], revoked: dict[str, str], kept: dict[str, str] | None = None) -> None:
    if kept is None:
        try:
            kept = _read_trust()["kept"]
        except OutboxError:
            kept = {}
    outbox._write_state(_trust_path(), json.dumps({"confirmed": confirmed, "revoked": revoked, "kept": kept}, sort_keys=True))


def accepted_main() -> str | None:
    """The last main this machine merged (or published): main only moves forward from here."""
    try:
        value = (outbox.sync_dir() / "accepted-main").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if _SHA.fullmatch(value) else None


def advance_accepted(repo: Path, sha: str) -> None:
    """Remember sha as the last accepted main, but only ever forward: an older main put back on the hub never
    moves it back (a fork from there would then look like a descendant)."""
    if not _SHA.fullmatch(sha):
        return
    current = accepted_main()
    if current is not None and current != sha and _exists(repo, current) and (
            git(repo, "merge-base", "--is-ancestor", sha, current, check=False).returncode == 0):
        return
    outbox._write_state(outbox.sync_dir() / "accepted-main", sha + "\n")


def pending_revokes() -> list[str]:
    """Ids whose key this machine pinned and a trusted machine asked to revoke: tips they sign are refused until the
    owner decides (sync revoke <id> or sync trust <id>). Written by sync now, read by status without git."""
    data = outbox._read_json(outbox.sync_dir() / "pending-revokes.json", [])
    return [h for h in data if isinstance(h, str) and outbox.HOST_ID_RE.fullmatch(h)] if isinstance(data, list) else []


# ---------------------------------------------------------------------------
# Reading signatures from the history (local git only; a git failure raises)
# ---------------------------------------------------------------------------


def _verify_args() -> tuple[str, ...]:
    never = shutil.which("false") or "/bin/false"              # a pgp or x509 signature must never start gpg or gpgsm
    return ("-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={_folder() / 'allowed-signers'}",
            "-c", f"gpg.program={never}", "-c", f"gpg.openpgp.program={never}", "-c", f"gpg.x509.program={never}")


def _rev_list(repo: Path, revs: list[str], *options: str) -> list[str]:
    out = git(repo, "rev-list", *options, *revs).stdout
    return [s for s in out.split("\n") if _SHA.fullmatch(s)]


def _sig_cache_path() -> Path:
    return outbox.sync_dir() / "signatures.json"


def _signers(repo: Path, shas: list[str]) -> dict[str, str]:
    """sha -> fingerprint of a VALID ssh signature. A commit that is unsigned, altered, or signed with gpg or x509
    is not in the result. A valid signature never changes, so it is remembered."""
    cache = outbox._read_json(_sig_cache_path(), {})
    if not isinstance(cache, dict):
        cache = {}
    found = {s: cache[s] for s in shas if isinstance(cache.get(s), str) and FP_RE.fullmatch(cache[s])}
    todo = [s for s in dict.fromkeys(shas) if s not in found]
    grown = False
    for i in range(0, len(todo), _BATCH):
        chunk = todo[i:i + _BATCH]
        raw = git(repo, "log", "--no-walk=unsorted", "--format=%H%x00%G?%x00%GF", *chunk, extra=_verify_args()).stdout
        for line in raw.split("\n"):
            parts = line.split("\0")
            if len(parts) == 3 and parts[0] in chunk and parts[1] in ("G", "U") and FP_RE.fullmatch(parts[2]):
                found[parts[0]] = cache[parts[0]] = parts[2]
                grown = True
    if grown:
        with contextlib.suppress(OSError, OutboxError):
            outbox._write_state(_sig_cache_path(), json.dumps(cache))
    return found


def _exists(repo: Path, ref: str) -> bool:
    return git(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False).returncode == 0


def _trailers(repo: Path, revs: list[str]) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """(confirmations, revokes) as (signer fingerprint, id, fingerprint) of every valid signed commit with the trailer."""
    shas = _rev_list(repo, revs, "-E", f"--grep=^({CONFIRM_KEY}|{REVOKE_KEY}): ")
    signers = _signers(repo, shas)
    confirms: list[tuple[str, str, str]] = []
    revokes: list[tuple[str, str, str]] = []
    for sha in shas:
        if sha not in signers:
            continue
        message = git(repo, "cat-file", "commit", sha).stdout.partition("\n\n")[2]
        for line in message.rstrip("\n").rsplit("\n\n", 1)[-1].split("\n"):      # the trailer block: the last paragraph
            if (m := _TRAILER.fullmatch(line)):
                (confirms if m[1] == CONFIRM_KEY else revokes).append((signers[sha], m[2], m[3]))
    return confirms, revokes


def _tree_host_keys(repo: Path, rev: str) -> dict[str, set[str]]:
    """id -> fingerprints named by the host files of a commit's tree."""
    found: dict[str, set[str]] = {}
    names = [p for p in git(repo, "ls-tree", "-r", "-z", "--name-only", rev, "--", HOSTS_DIR, check=False).stdout.split("\0") if p]
    for rel in sorted(names)[:MAX_HOST_FILES]:
        info = _host_blob(repo, f"{rev}:{rel}", rel)
        if info is not None:
            found.setdefault(info["id"], set()).add(info["fingerprint"])
    return found


def _host_blob(repo: Path, spec: str, rel: str) -> dict[str, str] | None:
    size = git(repo, "cat-file", "-s", spec, check=False).stdout.strip()
    if not size.isdigit() or int(size) > MAX_HOST_FILE:
        return None
    done = git(repo, "cat-file", "blob", spec, check=False)
    return parse_host_file(rel, done.stdout) if done.returncode == 0 else None


# ---------------------------------------------------------------------------
# Who is trusted
# ---------------------------------------------------------------------------


@dataclass
class TrustState:
    ok: dict[str, str] = field(default_factory=dict)          # fingerprint -> id of every key trusted now
    revoked: dict[str, str] = field(default_factory=dict)
    pinned: set[str] = field(default_factory=set)             # typed in a terminal here (not only passed on)
    via: dict[str, str] = field(default_factory=dict)         # passed-on fingerprint -> fingerprint of the confirmer
    pending: dict[str, str] = field(default_factory=dict)     # pinned keys a trusted machine asked to revoke: not applied


def trust_state(repo: Path, extra_revs: list[str] | None = None, also_revoked: dict[str, str] | None = None) -> TrustState:
    """Trusted and revoked keys, from this machine's own list and from signed confirmations and revokes in the
    history of HEAD and extra_revs. also_revoked asks "what if these were revoked too" (to name the machines that would drop)."""
    parts = _read_trust()
    pinned, revoked, kept = parts["confirmed"], {**parts["revoked"], **(also_revoked or {})}, parts["kept"]
    me, mine = own_fingerprint(), outbox.host_id()
    revs = ["HEAD", *[r for r in (extra_revs or []) if _exists(repo, r)]]
    confirms, revokes = _trailers(repo, revs)
    host_keys: dict[str, set[str]] = {}
    for rev in revs:
        for host, keys in _tree_host_keys(repo, rev).items():
            host_keys.setdefault(host, set()).update(keys)
    state = TrustState(revoked=revoked, pinned={fp for fp in pinned if fp not in revoked})
    for _ in range(32):                                       # until nothing changes (a chain of confirmations settles quickly)
        state.ok = {fp: host for fp, host in pinned.items() if fp not in state.revoked} | {me: mine}
        state.via = {}
        grown = True
        while grown:
            grown = False
            for signer, host, fp in confirms:
                if (signer in state.ok and fp not in state.ok and fp not in state.revoked and host != mine
                        and host not in state.ok.values()
                        and fp in host_keys.get(host, ())):
                    state.ok[fp] = host
                    state.via[fp] = signer
                    grown = True
        state.pending = {fp: host for signer, host, fp in revokes
                         if signer in state.ok and fp in pinned and fp != me and fp not in kept and fp not in state.revoked}
        more = {fp: host for signer, host, fp in revokes
                if signer in state.ok and fp != me and fp not in state.revoked and fp not in pinned}
        if not more:
            break
        state.revoked.update(more)
    return state


@dataclass
class Tip:
    trusted: bool
    sha: str = ""
    fingerprint: str | None = None
    host: str | None = None                                   # the machine that wrote the tip, when its key is known
    member: bool = False                                      # this machine's own key is already part of main
    reason: str = ""                                          # why it is refused: untrusted, pending_revoke, rewrite, revoked_signer
    nothing_new: bool = False                                 # main is what this machine accepted, or older: nothing to judge


def judge_tip(repo: Path, ref: str) -> Tip:
    """May this machine merge ref (main)? Three questions about commits: is the tip signed with an ssh key this
    machine trusts (after the confirmations and revokes in its history are read); does it descend from the last main
    this machine accepted (an ancestor of it changes nothing); is none of the commits new since then signed by a key
    revoked here. member: may this machine also write main."""
    tip = git(repo, "rev-parse", f"{ref}^{{commit}}").stdout.strip()
    state = trust_state(repo, [ref])
    accepted = accepted_main()
    if accepted is not None and _exists(repo, accepted) and (
            tip == accepted or git(repo, "merge-base", "--is-ancestor", tip, accepted, check=False).returncode == 0):
        # main is what this machine accepted before, or older (a replay): there is nothing new to judge or take, and
        # a machine that is part of main may publish on top, whoever signed that tip
        return Tip(True, tip, None, None, member=_own_key_in(repo, ref, state), nothing_new=True)
    fp = _signers(repo, [tip]).get(tip)
    host = state.ok.get(fp or "") or state.revoked.get(fp or "") or next((h for (h, f) in _seen_hosts(repo) if f == fp), None)
    record_pending(sorted(set(state.pending.values())))
    if fp is None or fp not in state.ok:
        return Tip(False, tip, fp, host, reason="untrusted")
    if fp in state.pending:
        return Tip(False, tip, fp, host, reason="pending_revoke")
    if accepted is not None:
        if not _exists(repo, accepted) or git(repo, "merge-base", "--is-ancestor", accepted, tip, check=False).returncode != 0:
            return Tip(False, tip, fp, host, reason="rewrite")          # main did not move forward from what we accepted
        fresh = _rev_list(repo, [tip, f"^{accepted}"])
        if any(sig in state.revoked for sig in _signers(repo, fresh).values()):
            return Tip(False, tip, fp, host, reason="revoked_signer")
    return Tip(True, tip, fp, host, member=_own_key_in(repo, ref, state))


def record_pending(hosts: list[str]) -> None:
    path = outbox.sync_dir() / "pending-revokes.json"
    if hosts or path.exists():
        with contextlib.suppress(OSError, OutboxError):
            outbox._write_state(path, json.dumps(hosts))


def refresh_pending(repo: Path) -> None:
    """Rewrite the pending-revoke list after the owner decided (status reads it without git)."""
    record_pending(sorted(set(trust_state(repo, ["refs/sync/main"]).pending.values())))


def own_commit_signed(repo: Path, sha: str) -> bool:
    """Is this commit signed by this machine's own key, checked the way every receiver checks it? Run before main is pushed."""
    return _signers(repo, [sha]).get(sha) == own_fingerprint()


def _own_key_in(repo: Path, ref: str, state: TrustState) -> bool:
    """Is this machine's key part of main: it signed one of its commits, or a trusted machine confirmed it?"""
    me = own_fingerprint()
    mine = f"host-{outbox.host_id()}@reflect-sync.invalid"
    candidates = _rev_list(repo, [ref], "-n", "50", f"--author={mine}", "--fixed-strings")
    if any(sig == me for sig in _signers(repo, candidates).values()):
        return True
    confirms, _revokes = _trailers(repo, [ref])
    return any(fp == me and signer in state.ok and signer != me for signer, _host, fp in confirms)


# ---------------------------------------------------------------------------
# Who wrote a note (a label, never a gate; and the scope of --drop-notes)
# ---------------------------------------------------------------------------


def first_adds(repo: Path, rev: str = "HEAD") -> dict[str, str]:
    """path -> the commit that first added it, in one walk of the history (a rename is not an add, a merge adds
    nothing). Record boundaries carry a random token, so a path name cannot fake one."""
    token = secrets.token_hex(8)
    start, end = f"S{token}", f"E{token}"
    out = git(repo, "log", "--no-merges", "--reverse", "-M", "--diff-filter=A", "--name-only", "-z",
              f"--format=%x00{start}%x00%H%x00{end}", rev).stdout
    adds: dict[str, str] = {}
    for chunk in out.split(f"\0{start}\0")[1:]:
        sha, _, rest = chunk.partition(f"\0{end}")
        if not _SHA.fullmatch(sha):
            continue
        rest = rest[1:] if rest.startswith("\0") else rest
        rest = rest[1:] if rest[:1] in ("\n", "\0") else rest
        for name in rest.split("\0"):
            if name:
                adds.setdefault(name, sha)
    return adds


def last_writers(repo: Path, rev: str = "HEAD") -> dict[str, str]:
    """path -> the newest commit that wrote it (a merge writes nothing), in one walk of the history."""
    token = secrets.token_hex(8)
    start, end = f"S{token}", f"E{token}"
    out = git(repo, "log", "--no-merges", "-M", "--name-only", "-z", f"--format=%x00{start}%x00%H%x00{end}", rev).stdout
    last: dict[str, str] = {}
    for chunk in out.split(f"\0{start}\0")[1:]:
        sha, _, rest = chunk.partition(f"\0{end}")
        if not _SHA.fullmatch(sha):
            continue
        rest = rest[1:] if rest.startswith("\0") else rest
        rest = rest[1:] if rest[:1] in ("\n", "\0") else rest
        for name in rest.split("\0"):
            if name:
                last.setdefault(name, sha)
    return last


def source_hosts(repo: Path, rels: list[str]) -> dict[str, str]:
    """rel -> the machine whose key signed the commit that first added it, or "unknown". A label only."""
    if not rels:
        return {}
    state = trust_state(repo)
    adds = first_adds(repo)
    shas = [adds[r] for r in rels if r in adds]
    signers = _signers(repo, shas)
    names = {**state.revoked, **state.ok}
    return {r: names.get(signers.get(adds.get(r, ""), ""), "unknown") for r in rels}


def source_host(repo: Path, rel: str) -> str:
    return source_hosts(repo, [rel])[rel]


# ---------------------------------------------------------------------------
# Hosts, confirming, revoking
# ---------------------------------------------------------------------------


def _host_branches(repo: Path) -> list[str]:
    """Ids of the machines whose branches were fetched as data (refs/sync/hosts/<id>)."""
    names = git(repo, "for-each-ref", "--format=%(refname)", HOST_REFS + "/", check=False).stdout.split("\n")
    prefix = HOST_REFS + "/"
    return sorted({n[len(prefix):] for n in names if n.startswith(prefix) and outbox.HOST_ID_RE.fullmatch(n[len(prefix):])})


def _seen_hosts(repo: Path) -> dict[tuple[str, str], tuple[dict[str, str], str]]:
    """(id, fingerprint) -> (host file info, text) from this machine's tree and from the branches fetched as data."""
    seen: dict[tuple[str, str], tuple[dict[str, str], str]] = {}
    sources = [(f"HEAD:{rel}", rel) for rel in sorted(
        p for p in git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", HOSTS_DIR).stdout.split("\0") if p)]
    sources += [(f"{HOST_REFS}/{b}:{HOSTS_DIR}/{b}.yaml", f"{HOSTS_DIR}/{b}.yaml") for b in _host_branches(repo)]
    for spec, rel in sources[:MAX_HOST_FILES]:
        size = git(repo, "cat-file", "-s", spec, check=False).stdout.strip()
        if not size.isdigit() or int(size) > MAX_HOST_FILE:
            continue
        done = git(repo, "cat-file", "blob", spec, check=False)
        info = parse_host_file(rel, done.stdout) if done.returncode == 0 else None
        if info is not None:
            seen.setdefault((info["id"], info["fingerprint"]), (info, done.stdout))
    return seen


def host_rows(repo: Path) -> list[dict]:
    """Every host file this machine has seen, with its state: "this machine", "trusted" (pinned or passed on),
    "pending" (new), "changed" (another key of this id is trusted), or "revoked"."""
    state = trust_state(repo, ["refs/sync/main"])
    own, me = outbox.host_id(), own_fingerprint()
    rows = []
    for (host, fp), (info, _text) in sorted(_seen_hosts(repo).items()):
        if host == own:
            status = "this machine" if fp == me else "changed"
        elif fp in state.revoked:
            status = "revoked"
        elif fp in state.pending:
            status = "revoke pending"
        elif fp in state.ok:
            status = "trusted"
        elif host in state.ok.values():
            status = "changed"
        else:
            status = "pending"
        rows.append({"id": host, "fingerprint": fp, "state": status, "retired": info["status"] == "retired",
                     "pinned": fp in state.pinned})
    return rows[:MAX_HOST_FILES]


def _reset(repo: Path) -> None:
    """After a failed step: nothing half-staged is left in the outbox."""
    with contextlib.suppress(OutboxError):
        git(repo, "reset", "-q", "--hard", "HEAD", check=False)


def confirm_host(repo: Path, host: str, typed: str) -> str:
    """The owner pins another machine's key: the typed fingerprint must equal the one in a host file seen here.
    First a signed commit "Sync-Confirm" (it carries the host file, so main names the key), then this machine's list;
    a re-run after a failure in between completes the confirmation. Caller holds the lock."""
    if not outbox.HOST_ID_RE.fullmatch(host):
        raise TrustError("that is not a machine id")
    if host == outbox.host_id():
        raise TrustError("this machine is already trusted")
    seen = _seen_hosts(repo)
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
    if fp in state.pending:                                    # the owner keeps a key a trusted machine asked to revoke
        parts = _read_trust()
        _save_trust(parts["confirmed"], parts["revoked"], {**parts["kept"], fp: host})
        refresh_pending(repo)
        return fp
    if fp in state.pinned:
        raise TrustError("that machine is already confirmed here")
    pinned, revoked = load_trust()
    older = {old: owner for old, owner in state.ok.items() if owner == host and old != fp}     # a new key replaces the old
    me = own_fingerprint()
    done_already = (me, host, fp) in _trailers(repo, ["HEAD"])[0]
    if not done_already:
        try:
            rel = f"{HOSTS_DIR}/{host}.yaml"
            if (repo / rel).exists() and (repo / rel).read_text(encoding="utf-8") == text:
                pass
            else:
                (repo / HOSTS_DIR).mkdir(exist_ok=True)
                (repo / rel).write_text(text, encoding="utf-8")
                git(repo, "add", "--", rel)
            lines = [f"{CONFIRM_KEY}: {host} {fp}", *[f"{REVOKE_KEY}: {host} {old}" for old in sorted(older)]]
            git(repo, "commit", "-q", "--allow-empty", "-m", "sync: confirm a machine", "-m", "\n".join(lines))
            outbox._update_state(commits=1)
        except BaseException:
            _reset(repo)
            raise
    for old in older:
        pinned.pop(old, None)
        revoked[old] = host
    pinned[fp] = host
    _save_trust(pinned, revoked)
    refresh_pending(repo)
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
    """Stop trusting a machine's keys here. First a signed commit "Sync-Revoke" (machines that trust this one
    follow it) with the host file marked retired, then the removal when asked, then this machine's list; a re-run
    after a failure completes it. With drop_notes every note, sidecar and record whose FIRST adding commit one of its
    keys signed is removed (a note another machine started and it only merged or edited stays). Caller holds the lock."""
    if not outbox.HOST_ID_RE.fullmatch(host):
        raise TrustError("that is not a machine id")
    me = own_fingerprint()
    if host == outbox.host_id():
        raise TrustError("this machine cannot revoke itself: use another machine")
    state = trust_state(repo, ["refs/sync/main"])
    confirms, _revokes = _trailers(repo, ["HEAD", *(["refs/sync/main"] if _exists(repo, "refs/sync/main") else [])])
    keys = {fp for fp, owner in state.ok.items() if owner == host}
    keys |= {fp for (h, fp) in _seen_hosts(repo) if h == host} | {fp for _s, h, fp in confirms if h == host}
    keys |= {fp for fp, owner in state.revoked.items() if owner == host}
    keys.discard(me)
    if not keys:
        raise TrustError("no such machine is known here")
    ok_after = trust_state(repo, ["refs/sync/main"], also_revoked={fp: host for fp in keys})
    dependants = sorted({owner for fp, owner in state.ok.items() if fp not in ok_after.ok and fp not in keys})
    if dependants and not anyway:
        raise DependantsError(dependants)
    result = Revoked(dependants=dependants)
    if _exists(repo, "refs/sync/main"):
        tip = git(repo, "rev-parse", "refs/sync/main^{commit}").stdout.strip()
        accepted = accepted_main()
        old_news = accepted is not None and _exists(repo, accepted) and (
            tip == accepted or git(repo, "merge-base", "--is-ancestor", tip, accepted, check=False).returncode == 0)
        result.closed_main = not old_news and _signers(repo, [tip]).get(tip) in keys
    pinned, revoked = load_trust()
    try:
        _commit_revoke(repo, host, keys, me)
        if drop_notes:
            result.dropped, result.kept = _drop_added_by(repo, keys, state)
    except BaseException:
        _reset(repo)
        raise
    for fp in keys:
        pinned.pop(fp, None)
        revoked[fp] = host
    _save_trust(pinned, revoked)
    refresh_pending(repo)
    return result


def _commit_revoke(repo: Path, host: str, keys: set[str], me: str) -> None:
    done = {fp for signer, h, fp in _trailers(repo, ["HEAD"])[1] if signer == me and h == host}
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
    """Remove the notes whose first adding commit one of these keys signed, unless another trusted key wrote them
    last (that machine's work stays; the count per machine is returned). One walk for who added, one for who wrote last."""
    from reflect_kb import outbox_merge

    adds, last = first_adds(repo), last_writers(repo)
    in_head = set(git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").stdout.split("\0")) - {""}
    wanted = {p: s for p, s in adds.items() if p in in_head and not outbox_merge._unsafe_name(p)
              and (outbound.classify(p) in ("note", "sidecar") or outbox_merge._is_record(p))}
    signers = _signers(repo, sorted(set(wanted.values()) | {last.get(p, "") for p in wanted if p in last}))
    mine = {p for p, s in wanted.items() if signers.get(s) in keys}
    kept: dict[str, int] = {}
    for p in sorted(mine):
        later = signers.get(last.get(p, ""))
        if later is not None and later not in keys and later in state.ok:
            mine.discard(p)
            kept[state.ok[later]] = kept.get(state.ok[later], 0) + (1 if outbound.classify(p) == "note" else 0)
    mine |= {p[: -len(".md")] + outbound.SIDECAR_SUFFIX for p in list(mine)
             if outbound.classify(p) == "note" and p[: -len(".md")] + outbound.SIDECAR_SUFFIX in in_head}
    if not mine:
        return 0, kept
    for path in sorted(mine):
        git(repo, "rm", "-q", "-f", "--", path)
    git(repo, "commit", "-q", "-m", "sync: drop what a revoked machine added")
    outbox._update_state(commits=1)
    return len(mine), kept
