"""Signing and trust (slice 4a): whose main a machine will merge.

Every commit a machine makes in its outbox is signed with its own ssh key (made by sync init, private, never in the
outbox). hosts/<id>.yaml names a machine's id and public key. Trust is about the last writer of main:

1. A machine merges main only when its tip is signed with an ssh key it trusts (a signed tip fixes the whole tree and
   history under it), main descends from the last main it accepted, and none of the commits new since then names a
   key that was revoked before them. Otherwise it takes and publishes nothing, and says who wrote the tip.
2. It writes main only when main does not exist and it never accepted one, or when it trusts the tip and its own key
   is already part of main (it signed a commit there, or a trusted machine confirmed it).
3. A key is trusted when it is this machine's own, when the owner pinned it (sync trust: the fingerprint is typed
   in a terminal), or when a trusted machine signed "Sync-Confirm: <id> <fingerprint>" and a host file names that id
   and key, the id is not this machine's and has no other trusted key. A "Sync-Revoke: <id> <fingerprint>" signed by
   a trusted machine is followed by everyone (never for the follower's own key) and a revoked key stays revoked.

Trust is read from the key fingerprint, never the author field. Only ssh signatures are read; gpg is never started.
A git command that fails while checking stops the sync. No network path.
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
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reflect_kb import outbox
from reflect_kb.outbox import OutboxError, git

HOSTS_DIR = "hosts"
CONFIRM_KEY, REVOKE_KEY = "Sync-Confirm", "Sync-Revoke"
HOST_PATH = re.compile(r"hosts/([0-9a-f]{16})\.yaml")
FP_RE = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
REPLACE_KEY = "Sync-Replace"
RECLAIM_KEY = "Sync-Reclaim"
NO_MAIN = "0" * 40                                          # the bad sha of a reclaim when the hub had no main
_RECLAIM = re.compile(rf"{RECLAIM_KEY}: ([0-9a-f]{{40}}|[0-9a-f]{{64}}) ([0-9a-f]{{16}}|SHA256:[A-Za-z0-9+/]{{43}}|unknown)")
_TRAILER = re.compile(r"(Sync-Confirm|Sync-Revoke): ([0-9a-f]{16}) (SHA256:[A-Za-z0-9+/]{43})")
MAX_HOST_FILE, MAX_HOST_FILES, MIN_GIT, _BATCH = 1024, 256, (2, 34), 100
_ED25519 = struct.pack(">I", 11) + b"ssh-ed25519"
PUSHED_REFS = "refs/sync/pushed"                           # the last tip of its own branch this machine pushed (set only by this machine)
HOST_REFS = "refs/sync/hosts"                                 # other machines' branches, fetched as data only


class TrustError(OutboxError):
    """A trust command was refused (an unknown machine, a fingerprint that does not match, this machine itself)."""


# ---------------------------------------------------------------------------
# This machine's key
# ---------------------------------------------------------------------------


def trust_folder() -> Path:
    return outbox.sync_dir() / outbox.SIGNING_DIR


def _fp_of_blob(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def fingerprint(public: str) -> str | None:
    """SHA256 fingerprint of an ssh-ed25519 public key line (a comment is ignored), as ssh-keygen prints it."""
    parts = public.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return None
    return _fp_of_blob(blob) if len(blob) == len(_ED25519) + 4 + 32 and blob.startswith(_ED25519) else None


def git_can_sign() -> bool:
    """Is git new enough (2.34) to sign and check commits with an ssh key?"""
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


def ensure_key(host: str) -> bool:
    """Make this machine's signing key (ed25519, no passphrase, 0600 in a 0700 folder) once. True when it was made now."""
    if not git_can_sign():
        raise OutboxError("signing needs git 2.34 or newer (it signs and checks commits with an ssh key)")
    folder = outbox._private_dir(trust_folder())
    key, pub = folder / "key", folder / "key.pub"
    made = not key.exists()
    if made and _ssh_keygen("-q", "-t", "ed25519", "-N", "", "-C", f"reflect-sync-{host}", "-f", str(key)).returncode:
        raise OutboxError("ssh-keygen could not make the signing key")
    key.chmod(0o600)
    if not pub.is_file():
        done = _ssh_keygen("-y", "-f", str(key))
        if done.returncode:
            raise OutboxError("the signing key is damaged")
        pub.write_text(done.stdout, encoding="utf-8")
    own_fingerprint()
    if not (folder / "allowed-signers").exists():             # git needs the file; it stays empty (trust is decided here)
        (folder / "allowed-signers").write_text("", encoding="utf-8")
    return made


def start_trust_list() -> None:
    """A new, empty trust list: nothing is trusted until the owner types a fingerprint, and no main was accepted yet."""
    save_trust({"confirmed": {}, "revoked": {}, "accepted": ""})


def public_key() -> str:
    try:
        return " ".join((trust_folder() / "key.pub").read_text(encoding="utf-8").split()[:2])
    except OSError as exc:
        raise OutboxError("this machine has no signing key: run reflect sync init") from exc


def own_fingerprint() -> str:
    fp = fingerprint(public_key())
    if fp is None:
        raise OutboxError("the signing key is damaged")
    return fp


# ---------------------------------------------------------------------------
# Host files
# ---------------------------------------------------------------------------


def is_host_path(path: str) -> bool:
    return HOST_PATH.fullmatch(path) is not None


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
    key, status = data.get("key"), data.get("status", "active")
    if not isinstance(key, str) or len(key.split()) != 2 or (fp := fingerprint(key)) is None or status not in ("active", "retired"):
        return None
    return {"id": found[1], "key": " ".join(key.split()), "fingerprint": fp, "status": status}


# ---------------------------------------------------------------------------
# The trust list: pinned keys, revoked keys and the last accepted main, in one file (missing means damaged)
# ---------------------------------------------------------------------------


def _trust_path() -> Path:
    return outbox.sync_dir() / "trust.json"


def load_trust() -> dict:
    """{"confirmed": {fp: id}, "revoked": {fp: id}, "accepted": sha or ""}. A list that is missing or unreadable stops
    the sync: reading it as empty would trust a revoked machine again and forget the last accepted main."""
    try:
        data = json.loads(_trust_path().read_text(encoding="utf-8"))
        for name in ("confirmed", "revoked", *(("advisory",) if "advisory" in data else ())):
            if not isinstance(data[name], dict) or not all(
                    FP_RE.fullmatch(k) and isinstance(v, str) and outbox.HOST_ID_RE.fullmatch(v) for k, v in data[name].items()):
                raise ValueError(name)
        if data["accepted"] != "" and not (isinstance(data["accepted"], str) and _SHA.fullmatch(data["accepted"])):
            raise ValueError("accepted")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise OutboxError("the trust list is missing or unreadable: no sync runs until it is restored "
                          "(restore it, or run reflect sync rekey to start again as a new machine; pinned keys must be typed again)") from exc
    return data


def save_trust(data: dict) -> None:
    outbox._write_state(_trust_path(), json.dumps(data, sort_keys=True))


def accepted_main() -> str | None:
    return load_trust()["accepted"] or None


def _is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def advance_accepted(repo: Path, sha: str) -> None:
    """Remember sha as the last accepted main, but only forward: an older main put back on the hub never moves it back."""
    data = load_trust()
    current = data["accepted"]
    if _SHA.fullmatch(sha) and not (current and current != sha and _exists(repo, current) and _is_ancestor(repo, sha, current)):
        save_trust({**data, "accepted": sha, "revoked": {**data["revoked"], **trust_state(repo).revoked}})   # keep what was followed


# ---------------------------------------------------------------------------
# Reading the history (local git only; a git failure raises)
# ---------------------------------------------------------------------------


def _verify_args() -> tuple[str, ...]:
    never = shutil.which("false") or "/bin/false"              # a pgp or x509 signature must never start gpg or gpgsm
    return ("-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={trust_folder() / 'allowed-signers'}",
            "-c", f"gpg.program={never}", "-c", f"gpg.openpgp.program={never}", "-c", f"gpg.x509.program={never}")


def _rev_list(repo: Path, revs: list[str], *options: str) -> list[str]:
    return [s for s in git(repo, "rev-list", *options, *revs).stdout.split("\n") if _SHA.fullmatch(s)]


def _exists(repo: Path, ref: str) -> bool:
    return git(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False).returncode == 0


def commit_signers(repo: Path, shas: list[str]) -> dict[str, str]:
    """sha -> fingerprint of a VALID ssh signature (git checks it). Unsigned, altered, gpg or x509 commits are not in
    the result. A valid signature never changes, so it is remembered."""
    path = outbox.sync_dir() / "signatures.json"
    cache = outbox._read_json(path, {})
    cache = cache if isinstance(cache, dict) else {}
    found = {s: cache[s] for s in shas if isinstance(cache.get(s), str) and FP_RE.fullmatch(cache[s])}
    todo = [s for s in dict.fromkeys(shas) if s not in found]
    for i in range(0, len(todo), _BATCH):
        chunk = todo[i:i + _BATCH]
        raw = git(repo, "log", "--no-walk=unsorted", "--format=%H%x00%G?%x00%GF", *chunk, extra=_verify_args()).stdout
        for line in raw.split("\n"):
            parts = line.split("\0")
            if len(parts) == 3 and parts[0] in chunk and parts[1] in ("G", "U") and FP_RE.fullmatch(parts[2]):
                found[parts[0]] = cache[parts[0]] = parts[2]
    if todo:
        with contextlib.suppress(OSError, OutboxError):
            outbox._write_state(path, json.dumps(cache))
    return found


_SIGNATURE_HEADERS = ("gpgsig", "gpgsig-sha256")    # in order of preference: a commit can carry both


def _embedded_keys(repo: Path, shas: list[str]) -> dict[str, str]:
    """sha -> fingerprint of the key a commit's ssh signature NAMES, read from the signature text with one git process
    and not verified. For a range that a verified tip vouches for, and for labels. The signature is read from the
    gpgsig header, or from gpgsig-sha256 when a commit has only that one."""
    keys: dict[str, str] = {}
    blobs = outbox.cat_blobs(repo, shas)
    if any(s not in blobs for s in shas):
        raise OutboxError("a commit to check could not be read: nothing was checked")
    for sha, body in blobs.items():
        head = body.split(b"\n\n", 1)[0].decode("utf-8", "replace").split("\n")
        armors: dict[str, list[str]] = {}
        inside: str | None = None
        for line in head:
            name = next((h for h in _SIGNATURE_HEADERS if line.startswith(h + " ")), None)
            if name is not None:
                inside, line = name, line[len(name) + 1:]
                armors[name] = []
            elif inside and line.startswith(" "):
                line = line[1:]
            else:
                inside = None
            if inside:
                armors[inside].append(line)
        armor = next((armors[h] for h in _SIGNATURE_HEADERS if h in armors), [])
        try:
            blob = base64.b64decode("".join(x for x in armor if x and not x.startswith("-----")), validate=True)
            if blob.startswith(b"SSHSIG"):
                size = struct.unpack(">I", blob[10:14])[0]
                keys[sha] = _fp_of_blob(blob[14:14 + size])
        except (ValueError, struct.error):
            continue
    return keys


def _trailers(repo: Path, revs: list[str]) -> tuple[list[tuple[str, str, str, str]], list[tuple[str, str, str, str]]]:
    """(confirmations, revokes) as (signer fingerprint, id, fingerprint, commit) of every validly signed commit with the trailer."""
    shas = _rev_list(repo, revs, "-E", f"--grep=^({CONFIRM_KEY}|{REVOKE_KEY}): ")
    signers = commit_signers(repo, shas)
    confirms: list[tuple[str, str, str, str]] = []
    revokes: list[tuple[str, str, str, str]] = []
    for sha in (s for s in shas if s in signers):
        message = git(repo, "cat-file", "commit", sha).stdout.partition("\n\n")[2]
        for line in message.rstrip("\n").rsplit("\n\n", 1)[-1].split("\n"):      # the trailer block: the last paragraph
            if (m := _TRAILER.fullmatch(line)):
                (confirms if m[1] == CONFIRM_KEY else revokes).append((signers[sha], m[2], m[3], sha))
    return confirms, revokes


def _host_blob(repo: Path, spec: str, rel: str) -> tuple[dict[str, str], str] | None:
    size = git(repo, "cat-file", "-s", spec, check=False).stdout.strip()
    done = git(repo, "cat-file", "blob", spec, check=False) if size.isdigit() and int(size) <= MAX_HOST_FILE else None
    info = parse_host_file(rel, done.stdout) if done is not None and done.returncode == 0 else None
    return (info, done.stdout) if info is not None and done is not None else None


def _host_branches(repo: Path) -> list[str]:
    """Ids of the machines whose branches were fetched as data (refs/sync/hosts/<id>)."""
    prefix = HOST_REFS + "/"
    names = git(repo, "for-each-ref", "--format=%(refname)", prefix, check=False).stdout.split("\n")
    return sorted({n[len(prefix):] for n in names if n.startswith(prefix) and outbox.HOST_ID_RE.fullmatch(n[len(prefix):])})


def _seen_hosts(repo: Path, revs: tuple[str, ...] = ("HEAD",)) -> dict[tuple[str, str], tuple[dict[str, str], str]]:
    """(id, fingerprint) -> (host file info, text) from the trees of revs and from the branches fetched as data."""
    sources: list[tuple[str, str]] = []
    for rev in revs:
        names = git(repo, "ls-tree", "-r", "-z", "--name-only", rev, "--", HOSTS_DIR, check=False).stdout.split("\0")
        sources += [(f"{rev}:{rel}", rel) for rel in sorted(p for p in names if p)]
    sources += [(f"{HOST_REFS}/{b}:{HOSTS_DIR}/{b}.yaml", f"{HOSTS_DIR}/{b}.yaml") for b in _host_branches(repo)]
    seen: dict[tuple[str, str], tuple[dict[str, str], str]] = {}
    for spec, rel in sources[:MAX_HOST_FILES]:
        if (blob := _host_blob(repo, spec, rel)) is not None:
            seen.setdefault((blob[0]["id"], blob[0]["fingerprint"]), blob)
    return seen


# ---------------------------------------------------------------------------
# Who is trusted
# ---------------------------------------------------------------------------


@dataclass
class TrustState:
    ok: dict[str, str] = field(default_factory=dict)          # fingerprint -> id of every key trusted now
    revoked: dict[str, str] = field(default_factory=dict)
    revoked_at: dict[str, list[str]] = field(default_factory=dict)   # fingerprint -> the trusted commits that revoke it
    conflicted: set[str] = field(default_factory=set)         # ids that confirmations gave two keys: neither counts
    two_keys_shown: set[str] = field(default_factory=set)     # for display only: ids not trusted because of a second key or id


def _settle(pinned: dict[str, str], me: str, mine: str, revoked: dict[str, str], closed_ids: set[str],
            confirms: list[tuple[str, str, str, str]], host_keys: dict[str, set[str]]) -> tuple[dict[str, str], set[str], set[str]]:
    """(fingerprint -> id of every key trusted, ids left out because confirmations gave them two keys, every key reached
    before anything is left out) for one set of revoked keys. A revoke counts when its signer was reached: leaving an id
    out takes trust away, never a revoke."""
    base = {fp: host for fp, host in pinned.items() if fp not in revoked} | {me: mine}
    closed = set(base.values()) | closed_ids                  # an id with a key of its own here, or a revoked key, takes no other
    out_ids: set[str] = set()
    out_keys: set[str] = set()
    reached: set[str] | None = None
    for _ in range(len(confirms) + 1):                        # each pass leaves out at least one more id or key, or ends
        pairs: set[tuple[str, str]] = set()
        signers = set(base)
        grown = True
        while grown:
            grown = False
            for signer, host, fp, _sha in confirms:
                if ((fp, host) not in pairs and signer in signers and fp not in base and fp not in revoked and host not in closed
                        and host not in out_ids and fp not in out_keys and fp in host_keys.get(host, ())):
                    pairs.add((fp, host))
                    signers.add(fp)
                    grown = True
        reached = signers if reached is None else reached
        two_keys = {h for h, n in Counter(h for _fp, h in pairs).items() if n > 1}
        two_ids = {fp for fp, n in Counter(fp for fp, _h in pairs).items() if n > 1}
        if not two_keys and not two_ids:
            return base | dict(pairs), out_ids, reached
        out_ids |= two_keys
        out_keys |= two_ids
    raise TrustError("the trust list does not settle: nothing was trusted")


def trust_state(repo: Path, extra_revs: list[str] | None = None, also_revoked: dict[str, str] | None = None) -> TrustState:
    """Trusted and revoked keys, from this machine's own list and from signed confirmations and revokes in the history of
    HEAD and extra_revs. also_revoked asks "what if these were revoked too" (to name the machines that would drop).
    One id has one key and one key has one id ("a new key is a new machine"): an id with a key pinned here or a revoked key
    takes no other, and an id or a key that confirmations give two partners counts for nothing. Each step is a set
    fixpoint, so the order of the confirmations never matters."""
    data = load_trust()
    pinned = data["confirmed"]
    state = TrustState(revoked={**data["revoked"], **(also_revoked or {})})
    me, mine = own_fingerprint(), outbox.host_id()
    revs = ["HEAD", *[r for r in (extra_revs or []) if _exists(repo, r)]]
    confirms, revokes = _trailers(repo, revs)
    host_keys: dict[str, set[str]] = {}
    for host, fp in _seen_hosts(repo, tuple(revs)):
        host_keys.setdefault(host, set()).add(fp)
    closed_ids = set(state.revoked.values())
    reached: set[str] = set()
    for _ in range(2 * len(revokes) + 2):                     # each round adds a revoked key or a closed id, or ends
        state.ok, state.conflicted, reached = _settle(pinned, me, mine, state.revoked, closed_ids, confirms, host_keys)
        counted = [(host, fp) for signer, host, fp, _sha in revokes if signer in reached and fp != me]
        more = {fp: host for host, fp in counted if fp not in state.revoked}
        named = {host for host, _fp in counted} - closed_ids  # every id a counted revoke names, not only the one kept per key
        if not more and not named:
            break
        state.revoked.update(more)
        closed_ids |= named
    else:
        raise TrustError("the trust list does not settle: nothing was trusted")
    state.revoked_at = {}
    for signer, _host, fp, sha in revokes:
        if signer in reached and fp in state.revoked:
            state.revoked_at.setdefault(fp, []).append(sha)
    state.two_keys_shown = _two_keys_shown(state, pinned, me, reached, confirms, revokes, host_keys)
    return state


def _two_keys_shown(state: TrustState, pinned: dict[str, str], me: str, reached: set[str],
                    confirms: list[tuple[str, str, str, str]], revokes: list[tuple[str, str, str, str]],
                    host_keys: dict[str, set[str]]) -> set[str]:
    """Ids to show as "two keys" (display only, trust is decided above): ids that confirmations gave two keys, ids that
    share one key, and ids a revoke named with a key other than their own, when none of their keys is trusted."""
    ids_of: dict[str, set[str]] = {}
    for fp, host in pinned.items():
        ids_of.setdefault(fp, set()).add(host)
    for signer, host, fp, _sha in confirms:
        if signer in reached and fp in host_keys.get(host, ()):
            ids_of.setdefault(fp, set()).add(host)
    shown = set(state.conflicted)
    shown |= {h for fp, hosts in ids_of.items() if len(hosts) > 1 and fp not in state.revoked for h in hosts}
    shown |= {host for signer, host, fp, _sha in revokes
              if signer in reached and fp != me and any(k != fp and k not in state.revoked for k in host_keys.get(host, ()))}
    return {h for h in shown if not any(state.ok.get(k) == h for k in host_keys.get(h, ()))}


@dataclass
class Tip:
    trusted: bool
    sha: str = ""
    fingerprint: str | None = None
    host: str | None = None                                   # the machine that wrote the tip, when its key is known
    member: bool = False                                      # this machine's own key is already part of main
    reason: str = ""                                          # untrusted, rewrite or revoked_signer
    nothing_new: bool = False                                 # main is what this machine accepted, or older
    reclaimed: bool = False                                   # a trusted machine put a main on top of an untrusted or rewritten one


def reclaim_trailer(repo: Path, sha: str) -> tuple[str, str] | None:
    """(the sha it replaced, the writer) from a Sync-Reclaim trailer, or None. Whether it counts is judge_tip's decision."""
    message = git(repo, "cat-file", "commit", sha).stdout.partition("\n\n")[2]
    for line in message.rstrip("\n").rsplit("\n\n", 1)[-1].split("\n"):
        if (m := _RECLAIM.fullmatch(line)):
            return m[1], m[2]
    return None


def is_reclaim(repo: Path, sha: str) -> bool:
    return reclaim_trailer(repo, sha) is not None


def _reclaim_covered(repo: Path, tip: str, state: TrustState, accepted: str | None) -> list[str]:
    """The tips that trusted reclaim commits in tip's history replaced (a trailer counts only when it names the commit's own
    first parent, the shape sync reclaim writes). They and what is below them do not count as new
    commits when the keys are checked: the reclaim's tree covers their content, and a machine that was behind would otherwise
    stay closed for a revoked writer that was already put back."""
    out = []
    for sha in _rev_list(repo, [tip], "-n", "20", f"--grep=^{RECLAIM_KEY}: "):
        found = reclaim_trailer(repo, sha)
        first = git(repo, "rev-parse", "-q", "--verify", f"{sha}^1", check=False).stdout.strip()
        if (found and found[0] == first and commit_signers(repo, [sha]).get(sha) in state.ok     # it covers only its own first parent
                and _reclaim_restores_an_accepted_main(repo, sha, accepted)):
            out.append(found[0])
    return out


def tree_seen_before(repo: Path, tip: str) -> bool:
    """Is the tree of tip one this machine already had: the tree of the main it accepted, or of a commit in its own history?"""
    tree = git(repo, "rev-parse", f"{tip}^{{tree}}").stdout.strip()
    accepted = accepted_main()
    if accepted and _exists(repo, accepted) and git(repo, "rev-parse", f"{accepted}^{{tree}}").stdout.strip() == tree:
        return True
    return tree in git(repo, "log", "-n", "500", "--format=%T", "HEAD", check=False).stdout.split()


def _reclaim_restores_an_accepted_main(repo: Path, tip: str, accepted: str | None) -> bool:
    """A reclaim brings nothing new: its tree is one this machine already had (see tree_seen_before), or the tree of an
    earlier main in its history that this machine would accept by the usual rules."""
    tree = git(repo, "rev-parse", f"{tip}^{{tree}}").stdout.strip()
    if tree_seen_before(repo, tip):
        return True
    for line in git(repo, "log", "-n", "500", "--format=%H %T", f"{tip}^@", check=False).stdout.splitlines():
        sha, _, found = line.partition(" ")
        if found == tree and _SHA.fullmatch(sha) and judge_tip(repo, sha, _inner=True).trusted:
            return True
    return False


def _reclaim_base(repo: Path, tip: str, state: TrustState, accepted: str | None) -> str | None:
    """The newest reclaim commit in tip's history that a trusted machine signed and that puts back a main this machine
    accepts. Main moved on after it (a machine published on top), so this is where the new commits start."""
    for sha in _rev_list(repo, [tip], "-n", "20", f"--grep=^{RECLAIM_KEY}: "):
        fp = commit_signers(repo, [sha]).get(sha)
        if fp in state.ok and is_reclaim(repo, sha) and _reclaim_restores_an_accepted_main(repo, sha, accepted):
            return sha
    return None


def judge_tip(repo: Path, ref: str, *, _inner: bool = False) -> Tip:
    """May this machine merge ref (main)? See the module doc. member: may this machine also write main."""
    tip = git(repo, "rev-parse", f"{ref}^{{commit}}").stdout.strip()
    accepted = accepted_main()
    behind = accepted is not None and _exists(repo, accepted) and (tip == accepted or _is_ancestor(repo, tip, accepted))
    if behind:                                                # what we accepted, or a replay of older: nothing new to judge
        # sync works from the accepted main then, so membership is read there: a machine confirmed after the replayed tip is in
        return Tip(True, tip, member=_own_key_in(repo, accepted, trust_state(repo, [accepted])), nothing_new=True)
    state = trust_state(repo, [ref])
    fp = commit_signers(repo, [tip]).get(tip)
    host = state.ok.get(fp or "") or state.revoked.get(fp or "") or next((h for (h, f) in _seen_hosts(repo) if f == fp), None)
    if not _inner and fp in state.ok and is_reclaim(repo, tip) and _reclaim_restores_an_accepted_main(repo, tip, accepted):
        return Tip(True, tip, fp, host, member=_own_key_in(repo, ref, state), reclaimed=True)    # an accepted main, put back on top
    if fp is None or fp not in state.ok:
        return Tip(False, tip, fp, host, reason="untrusted")
    if accepted is not None and (not _exists(repo, accepted) or not _is_ancestor(repo, accepted, tip)):
        base = None if _inner else _reclaim_base(repo, tip, state, accepted)         # a reclaim below the tip is a new start
        if base is None:
            return Tip(False, tip, fp, host, reason="rewrite")      # main did not move forward from what we accepted
        accepted = base
    # the new commits (all of them when nothing was accepted yet): one naming a revoked key is fine only at or below a
    # trusted commit that revokes that key
    covered = [] if _inner else _reclaim_covered(repo, tip, state, accepted)
    named = _embedded_keys(repo, _rev_list(repo, [tip, *([f"^{accepted}"] if accepted else []), *[f"^{c}" for c in covered]]))
    if any(key in state.revoked and not any(_is_ancestor(repo, sha, r) for r in state.revoked_at.get(key, []))
           for sha, key in named.items()):
        return Tip(False, tip, fp, host, reason="revoked_signer")
    return Tip(True, tip, fp, host, member=_own_key_in(repo, ref, state))


def own_commit_signed(repo: Path, sha: str) -> bool:
    """Is this commit signed by this machine's own key, checked the way every receiver checks it? Run before main is pushed."""
    return commit_signers(repo, [sha]).get(sha) == own_fingerprint()


def _own_key_in(repo: Path, ref: str, state: TrustState) -> bool:
    """Is this machine part of main? A machine it trusts now has confirmed its key (one this machine revoked itself still
    counts: a lone machine may revoke its partner); or main holds no confirmation of it at all and it signed a commit
    there (the first machine). A machine dropped by someone else's revoke is not."""
    me = own_fingerprint()
    mine = [signer for signer, _h, fp, _s in _trailers(repo, [ref])[0] if fp == me]
    if mine:
        by_me = {fp for signer, _h, fp, _s in _trailers(repo, ["HEAD", ref])[1] if signer == me}
        return any((signer in state.ok and signer != me) or signer in by_me for signer in mine)
    candidates = _rev_list(repo, [ref], "-n", "50", f"--author=host-{outbox.host_id()}@reflect-sync.invalid", "--fixed-strings")
    return any(sig == me for sig in commit_signers(repo, candidates).values())


# ---------------------------------------------------------------------------
# Who wrote a note: a label for recall, and the scope of --drop-notes
# ---------------------------------------------------------------------------


def _writers(repo: Path) -> tuple[dict[str, str], dict[str, str]]:
    """(path -> the commit that first added it, path -> the newest commit that wrote it), in one walk of the history. A
    merge writes nothing, except a replacement commit (it stands for commits of this machine that were never pushed, and
    carries the line Sync-Replace): what it wrote is what differs from all its parents. A rename adds nothing. Record
    boundaries carry a random token, so a path cannot fake one."""
    token = secrets.token_hex(8)
    start, end = f"S{token}", f"E{token}"
    out = git(repo, "log", "-M", "-c", "--name-status", "-z",
              f"--format=%x00{start}%x00%H%x00%P%x00%(trailers:key={REPLACE_KEY},valueonly)%x00{end}", "HEAD").stdout
    adds: dict[str, str] = {}
    last: dict[str, str] = {}
    for chunk in out.split(f"\0{start}\0")[1:]:                # newest first
        head, _, rest = chunk.partition(f"\0{end}")
        sha, _, tail = head.partition("\0")
        parents, _, replaces = tail.partition("\0")
        if not _SHA.fullmatch(sha):
            continue
        counts = len(parents.split())
        counted = counts <= 1 or bool(replaces.strip())          # a plain merge writes nothing
        tokens = iter(rest.lstrip("\0\n").split("\0"))
        for status in tokens:
            if not status:
                continue
            names = [next(tokens, "") for _ in range(2 if status[0] in "RC" and counts <= 1 else 1)]
            if not counted:
                continue
            if status[0] != "D" and "D" not in status:
                last.setdefault(names[-1], sha)
            if status[0] == "A" and set(status) == {"A"}:
                adds[names[0]] = sha                           # the oldest add is the one left at the end
    return adds, last


def source_hosts(repo: Path, rels: list[str]) -> dict[str, str]:
    """rel -> the machine whose key signed the commit that first added it, or "unknown". A label only."""
    if not rels:
        return {}
    adds = _writers(repo)[0]
    keys = _embedded_keys(repo, sorted({adds[r] for r in rels if r in adds}))
    state = trust_state(repo)
    names = {**state.revoked, **state.ok}
    return {r: names.get(keys.get(adds.get(r, ""), ""), "unknown") for r in rels}


