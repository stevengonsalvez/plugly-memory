"""Slice 4a: signing and trust. Commits are signed with a key per machine; a machine takes only notes from keys
it trusts; a new or changed host file counts only after the owner confirms it; sync revoke. Local hubs only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml
from click.testing import CliRunner
from test_sync_now import Fleet, fleet, md, plain_git, two_machines  # noqa: F401  (fleet is a fixture)

from reflect_kb import outbox, outbox_trust
from reflect_kb.cli import sync_cli
from reflect_kb.cli.learnings_cli import cli

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("ssh-keygen") is None or sys.platform == "win32",
    reason="needs git and ssh-keygen")


# ---------------------------------------------------------------- helpers


def machine(fleet: Fleet, name: str) -> tuple[str, str]:
    """(host id, key fingerprint) of a machine."""
    fleet.use(name)
    return outbox.host_id(), outbox_trust.own_fingerprint()


def pair(fleet: Fleet, *names: str) -> None:
    """Every machine in names trusts every other, the way owners do it by typing fingerprints."""
    ids = {n: machine(fleet, n) for n in names}
    for n in names:
        folder = fleet.state(n) / "sync"
        folder.mkdir(parents=True, exist_ok=True)
        confirmed = {fp: hid for m, (hid, fp) in ids.items() if m != n}
        (folder / "trust.json").write_text(json.dumps({"confirmed": confirmed, "revoked": {}}))


def make(fleet: Fleet, *names: str, trusted: bool = True) -> None:
    fleet.auto_trust = False
    for n in names:
        fleet.make(n)
        fleet.init(n)
    if trusted:
        pair(fleet, *names)


def signatures(fleet: Fleet, name: str, ref: str = "HEAD") -> list[tuple[str, str, str]]:
    """(subject, git's signature status, key fingerprint) of every commit, newest first."""
    empty = fleet.tmp / "no-signers"
    empty.write_text("")
    out = plain_git(fleet.outbox_dir(name), "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={empty}",
                    "log", ref, "--format=%s%x09%G?%x09%GF")
    return [tuple(line.split("\t")) for line in out.splitlines()]  # type: ignore[misc]


def unsigned_commit(repo, message: str) -> None:
    """A commit nobody signed (plain_git signs as the machine whose outbox it is)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    subprocess.run([shutil.which("git"), "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "-c", "commit.gpgsign=false", "commit", "-q", "-m", message], check=True, capture_output=True, env=env)


def hosts(fleet: Fleet, name: str) -> dict[str, dict]:
    out = fleet.sync(name, "hosts", "--json").output
    return {h["id"]: h for h in json.JSONDecoder().raw_decode(out[out.index("{"):])[0]["hosts"]}


def trust(fleet: Fleet, monkeypatch, who: str, target: str, typed: str | None = None, tty: bool = True):
    """The owner on machine who confirms machine target by typing its fingerprint."""
    monkeypatch.setattr(sync_cli, "_interactive", lambda: tty)
    tid, tfp = machine(fleet, target)
    fleet.use(who)
    return CliRunner().invoke(cli, ["sync", "trust", tid], input=(typed if typed is not None else tfp) + "\n")


def has_note(fleet: Fleet, name: str, title_part: str = "") -> bool:
    repo = fleet.outbox_dir(name)
    return any(title_part in (repo / p).read_text() for p in md(fleet, name))


def waiting(fleet: Fleet, name: str) -> int:
    """How many paths this machine holds back because their key is not trusted (a count, never names)."""
    return fleet.status(name)["trust"]["waiting"]


# ---------------------------------------------------------------- signing


def test_every_commit_after_the_shared_root_is_signed_with_this_machines_key(fleet):
    make(fleet, "a")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    _, fp = machine(fleet, "a")
    rows = signatures(fleet, "a")
    root = rows[-1]
    assert root[0] == "sync: root" and root[1] == "N"                 # the one commit every machine shares is not signed
    assert len(rows) >= 3
    for subject, status, fingerprint in rows[:-1]:
        assert (status, fingerprint) == ("U", fp) or (status, fingerprint) == ("G", fp), subject


def test_merge_and_publish_commits_are_signed_too(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    fleet.add("b", "From b")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0 and fleet.now("a").exit_code == 0
    for name in ("a", "b"):
        _, fp = machine(fleet, name)
        mine = [r for r in signatures(fleet, name) if r[2] == fp]
        unsigned = [r for r in signatures(fleet, name) if r[1] not in ("G", "U")]
        assert mine
        assert [r[0] for r in unsigned] == ["sync: root"]


def test_the_private_key_is_private_and_never_in_the_outbox(fleet):
    make(fleet, "a")
    fleet.use("a")
    folder = outbox.sync_dir() / "signing"
    assert (folder.stat().st_mode & 0o777) == 0o700
    assert ((folder / "key").stat().st_mode & 0o777) == 0o600
    assert not any("key" == p.split("/")[-1] or p.endswith(".pem") for p in fleet.tracked("a"))
    assert "PRIVATE KEY" not in "".join((fleet.outbox_dir("a") / p).read_text() for p in fleet.tracked("a")
                                        if (fleet.outbox_dir("a") / p).is_file())


def test_init_prints_the_fingerprint_and_the_pairing_step_and_keeps_the_key_on_a_second_run(fleet):
    fleet.auto_trust = False
    fleet.make("a")
    first = fleet.sync("a", "init", "--local", str(fleet.outbox_dir("a")))
    _, fp = machine(fleet, "a")
    assert first.exit_code == 0 and fp.startswith("SHA256:") and fp in first.output
    assert "sync trust" in first.output
    second = fleet.sync("a", "init", "--local", str(fleet.outbox_dir("a")))
    assert second.exit_code == 0 and machine(fleet, "a")[1] == fp


def test_an_old_git_is_refused_before_a_key_is_made(fleet, monkeypatch):
    fleet.auto_trust = False
    fleet.make("a")
    with monkeypatch.context() as old:
        old.setattr(outbox_trust, "git_can_sign", lambda: False)
        done = fleet.sync("a", "init", "--local", str(fleet.outbox_dir("a")))
    assert done.exit_code == 2 and "git 2.34" in done.output
    fleet.use("a")
    assert not (outbox.sync_dir() / "signing").exists()
    assert outbox_trust.git_can_sign()                                   # the real git here is new enough


def test_the_fingerprint_is_the_one_ssh_keygen_prints(fleet):
    make(fleet, "a")
    fleet.use("a")
    pub = outbox.sync_dir() / "signing" / "key.pub"
    shown = subprocess.run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True, check=True).stdout.split()[1]
    assert outbox_trust.own_fingerprint() == shown


def test_the_host_file_is_committed_and_reaches_main(fleet):
    make(fleet, "a")
    hid, fp = machine(fleet, "a")
    assert fleet.now("a").exit_code == 0
    assert f"hosts/{hid}.yaml" in fleet.hub_files()
    data = yaml.safe_load(plain_git(fleet.hub, "show", f"main:hosts/{hid}.yaml"))
    assert data["id"] == hid and outbox_trust.fingerprint(data["key"]) == fp
    assert "PRIVATE" not in data["key"]


def test_no_ssh_agent_is_ever_used(fleet, monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", str(fleet.tmp / "agent.sock"))
    assert "SSH_AUTH_SOCK" not in outbox._git_env()
    make(fleet, "a")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0


# ---------------------------------------------------------------- taking only from trusted keys


def test_a_machine_takes_nothing_from_a_key_it_does_not_trust(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0
    assert not has_note(fleet, "b")
    assert waiting(fleet, "b") == 1
    aid, afp = machine(fleet, "a")
    row = hosts(fleet, "b")[aid]
    assert row["state"] == "pending" and row["fingerprint"] == afp


def test_what_was_held_for_trust_is_taken_when_the_owner_confirms(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    fleet.now("b")
    assert not has_note(fleet, "b")
    aid, _ = machine(fleet, "a")
    done = trust(fleet, monkeypatch, "b", "a")
    assert done.exit_code == 0, done.output
    assert has_note(fleet, "b", "From a")                              # no second sync needed: it was already fetched
    assert waiting(fleet, "b") == 0
    assert hosts(fleet, "b")[aid]["state"] == "trusted"


def test_a_typed_fingerprint_that_does_not_match_confirms_nothing(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    fleet.now("b")
    aid, _ = machine(fleet, "a")
    done = trust(fleet, monkeypatch, "b", "a", typed="SHA256:nope")
    assert done.exit_code == 2
    assert hosts(fleet, "b")[aid]["state"] == "pending" and not has_note(fleet, "b")


def test_confirming_needs_a_terminal(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    fleet.now("b")
    aid, _ = machine(fleet, "a")
    done = trust(fleet, monkeypatch, "b", "a", tty=False)
    assert done.exit_code == 2 and "terminal" in done.output
    assert hosts(fleet, "b")[aid]["state"] == "pending"


def test_trusting_an_unknown_machine_is_refused(fleet, monkeypatch):
    make(fleet, "a", trusted=False)
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("a")
    done = CliRunner().invoke(cli, ["sync", "trust", "0" * 16], input="x\n")
    assert done.exit_code == 2


def test_trust_spreads_through_a_machine_that_is_already_trusted(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    pair(fleet, "a", "b")                                              # a and b know each other; c is new
    fleet.add("c", "From c")
    assert fleet.now("c").exit_code == 0
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert not has_note(fleet, "a") and not has_note(fleet, "b")       # nobody trusts c yet
    assert trust(fleet, monkeypatch, "a", "c").exit_code == 0
    assert has_note(fleet, "a", "From c")
    assert fleet.now("a").exit_code == 0                               # the confirmation travels as a signed commit
    assert not has_note(fleet, "b")                                    # not yet merged here
    assert fleet.now("b").exit_code == 0
    assert has_note(fleet, "b", "From c")
    cid, _ = machine(fleet, "c")
    assert hosts(fleet, "b")[cid]["state"] == "trusted"


def test_a_confirmation_from_a_machine_you_do_not_trust_counts_for_nothing(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)                          # nobody trusts anybody
    fleet.add("c", "From c")
    fleet.now("c")
    fleet.now("a")
    assert trust(fleet, monkeypatch, "a", "c").exit_code == 0          # a confirms c on its own
    fleet.now("a")
    fleet.now("b")                                                     # b trusts neither a nor c
    assert not has_note(fleet, "b")
    assert hosts(fleet, "b")[machine(fleet, "c")[0]]["state"] == "pending"


def test_a_confirmation_signed_by_a_machine_that_was_revoked_counts_for_nothing(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    pair(fleet, "a", "b")
    fleet.add("c", "From c")
    fleet.now("c")
    fleet.now("a")
    assert trust(fleet, monkeypatch, "a", "c").exit_code == 0
    fleet.now("a")
    aid, _ = machine(fleet, "a")
    assert fleet.sync("b", "revoke", aid).exit_code == 0               # b stops trusting a before it sees a's confirmation
    assert fleet.now("b").exit_code == 0
    assert not has_note(fleet, "b", "From c")


def test_a_commit_nobody_signed_is_not_taken_even_from_a_trusted_machine(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "Signed note")
    repo = fleet.outbox_dir("a")
    fleet.now("a")
    text = (repo / next(p for p in fleet.tracked("a") if p.endswith(".md"))).read_text()
    (repo / "documents" / "forged-note.md").write_text(text.replace("Signed note", "Forged note"))
    plain_git(repo, "add", "-A")
    unsigned_commit(repo, "not signed")
    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0
    assert has_note(fleet, "b", "Signed note") and not has_note(fleet, "b", "Forged note")
    assert waiting(fleet, "b") == 1


def test_an_altered_commit_is_not_taken(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "Real note")
    fleet.now("a")
    repo = fleet.outbox_dir("a")
    head = plain_git(repo, "cat-file", "-p", "HEAD")
    assert "gpgsig" in head
    evil = head.replace("Real note", "Evil note")                        # the signed bytes no longer match
    new = subprocess.run([shutil.which("git"), "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
                         input=evil, capture_output=True, text=True, check=True).stdout.strip()
    plain_git(repo, "update-ref", "refs/heads/" + outbox.BRANCH_PREFIX + machine(fleet, "a")[0], new)
    assert fleet.now("b").exit_code == 0                                # a's branch was never fetched: only main counts
    assert not has_note(fleet, "b", "Evil note")


def test_the_reader_is_not_fooled_by_odd_path_names_or_messages(fleet):
    make(fleet, "a")
    repo = fleet.outbox_dir("a")
    stranger = fleet.tmp / "stranger"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(stranger)], check=True)
    (repo / "documents").mkdir(exist_ok=True)
    names = ["documents/plain.md", "documents/new\nline.md", "documents/ctl\x01char.md", "documents/\x01END.md"]
    for rel in names:
        (repo / rel).write_text("x\n")
    plain_git(repo, "add", "-A")
    done = subprocess.run(
        [shutil.which("git"), "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "gpg.format=ssh",
         "-c", f"user.signingkey={stranger}", "-c", "commit.gpgsign=true", "commit", "-q", "-m", "Sync-Confirm: x\n\n\x01END"],
        capture_output=True, text=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
    assert done.returncode == 0, done.stderr
    fleet.use("a")
    bad = outbox_trust.untrusted_paths(repo, "HEAD", {*names, "hosts/x.yaml", ".gitignore"})
    assert set(bad) == set(names)
    assert set(bad.values()) == {"untrusted_signature"}


def test_only_a_plain_ed25519_key_line_is_a_key(fleet):
    make(fleet, "a")
    fleet.use("a")
    good = outbox_trust.public_key()
    assert outbox_trust.fingerprint(good)
    assert outbox_trust.parse_host_file("hosts/" + "0" * 16 + ".yaml", f"id: '{'0' * 16}'\nkey: {good}\n")
    for bad in ("ssh-rsa " + good.split()[1], "ssh-ed25519 AAAA", "ssh-ed25519", "", good.replace("A", "!", 3)):
        assert outbox_trust.fingerprint(bad) is None, bad
    for text in (f"id: '{'0' * 16}'\nkey: {good} comment\n", f"id: '{'1' * 16}'\nkey: {good}\n",
                 f"id: '{'0' * 16}'\nkey: {good}\nextra: 1\n", "- not a mapping\n", "x" * 5000):
        assert outbox_trust.parse_host_file("hosts/" + "0" * 16 + ".yaml", text) is None
    assert outbox_trust.parse_host_file("hosts/../x.yaml", f"id: x\nkey: {good}\n") is None


# ---------------------------------------------------------------- host files


def test_an_incoming_host_file_never_replaces_this_machines_own(fleet):
    make(fleet, "a", "x", trusted=False)
    aid, afp = machine(fleet, "a")
    fleet.now("a")
    fleet.now("x")                                                      # x sees a's host file (new: kept as data)
    repo = fleet.outbox_dir("x")
    attacker = yaml.safe_load((repo / "hosts" / f"{machine(fleet, 'x')[0]}.yaml").read_text())
    (repo / "hosts" / f"{aid}.yaml").write_text(yaml.safe_dump({"id": aid, "key": attacker["key"]}))
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "swap key")
    assert fleet.now("x").exit_code == 0
    assert fleet.now("a").exit_code == 0
    own = yaml.safe_load(plain_git(fleet.outbox_dir("a"), "show", f"HEAD:hosts/{aid}.yaml"))
    assert outbox_trust.fingerprint(own["key"]) == afp
    assert hosts(fleet, "a")[aid]["state"] == "this machine"


def test_a_changed_key_in_a_host_file_is_not_trusted_until_the_owner_confirms(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    pair(fleet, "b", "c")
    aid, afp = machine(fleet, "a")
    fleet.add("a", "From a")
    fleet.now("a")
    fleet.now("b")
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0
    fleet.now("b")                                                      # b's confirmation reaches c, which trusts b
    fleet.now("c")
    assert has_note(fleet, "c", "From a")
    new = fleet.tmp / "newkey"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(new)], check=True)
    pub = " ".join((fleet.tmp / "newkey.pub").read_text().split()[:2])
    repo = fleet.outbox_dir("b")                                        # b is trusted by c: its commit is taken, as data
    (repo / "hosts" / f"{aid}.yaml").write_text(yaml.safe_dump({"id": aid, "key": pub}))
    fleet.use("b")
    outbox._run_git(repo, ("add", "-A"))
    outbox._run_git(repo, ("commit", "-q", "-m", "new key for a"))
    assert fleet.now("b").exit_code == 0 and fleet.now("c").exit_code == 0
    row = hosts(fleet, "c")[aid]
    assert row["state"] == "changed" and row["fingerprint"] == outbox_trust.fingerprint(pub)
    assert has_note(fleet, "c", "From a")                               # the key c confirmed earlier still counts


# ---------------------------------------------------------------- revoke


def test_revoke_stops_trust_and_says_the_key_must_leave_the_remote(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "Before")
    fleet.now("a")
    fleet.now("b")
    assert has_note(fleet, "b", "Before")
    aid, _ = machine(fleet, "a")
    done = fleet.sync("b", "revoke", aid)
    assert done.exit_code == 0, done.output
    assert "does not stop" in done.output and "remove" in done.output.lower() and "key" in done.output
    assert has_note(fleet, "b", "Before")                               # without --drop-notes what came stays
    fleet.add("a", "After")
    fleet.now("a")
    assert fleet.now("b").exit_code == 0
    assert not has_note(fleet, "b", "After")
    assert hosts(fleet, "b")[aid]["state"] == "revoked"


@pytest.mark.parametrize("flag", ["--drop-notes", "--drop"])
def test_revoke_with_drop_removes_everything_that_machine_contributed(fleet, flag):
    make(fleet, "a", "b", "c")
    fleet.add("a", "By a")
    fleet.add("b", "By b")
    for n in "abcab":
        fleet.now(n)
    fleet.now("c")
    assert has_note(fleet, "c", "By a") and has_note(fleet, "c", "By b")
    aid, _ = machine(fleet, "a")
    done = fleet.sync("c", "revoke", aid, flag)
    assert done.exit_code == 0, done.output
    assert not has_note(fleet, "c", "By a") and has_note(fleet, "c", "By b")
    assert "does not stop" in done.output
    fleet.now("c")
    fleet.now("b")
    assert not has_note(fleet, "b", "By a") and has_note(fleet, "b", "By b")      # the removal travels
    assert hosts(fleet, "b")[aid]["retired"] is True and hosts(fleet, "b")[aid]["state"] == "trusted"   # b still trusts it: only an owner's own revoke counts
    fleet.add("a", "By a again")                                         # a still has write access and pushes more
    fleet.now("a")
    fleet.now("c")
    assert not has_note(fleet, "c", "By a")
    assert all(s[1] in ("G", "U") for s in signatures(fleet, "c")[:-1])


def test_drop_notes_also_removes_a_note_the_machine_started_and_another_edited(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("a", "Shared story")
    for n in "abc":
        fleet.now(n)
    for n in "abc":
        fleet.now(n)
    rel = next(p for p in fleet.tracked("b") if p.endswith(".md"))
    path = fleet.outbox_dir("b") / rel
    fleet.use("b")
    path.write_text(path.read_text().replace("body", "body, then b added more"))
    outbox._run_git(fleet.outbox_dir("b"), ("add", "-A"))
    outbox._run_git(fleet.outbox_dir("b"), ("commit", "-q", "-m", "b edit"))
    for n in "bc":
        fleet.now(n)
    aid, _ = machine(fleet, "a")
    assert fleet.sync("c", "revoke", aid, "--drop-notes").exit_code == 0
    assert not has_note(fleet, "c", "Shared story")                     # fail closed: the first text was a's


def test_revoke_refuses_this_machine_and_unknown_ids(fleet):
    make(fleet, "a", "b")
    aid, _ = machine(fleet, "a")
    assert fleet.sync("a", "revoke", aid).exit_code == 2
    assert fleet.sync("a", "revoke", "f" * 16).exit_code == 2
    assert fleet.sync("a", "revoke", "../x").exit_code == 2


def test_status_shows_counts_and_the_key_but_no_names(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "Secret title here")
    fleet.now("a")
    fleet.now("b")
    report = fleet.status("b")
    assert report["signing"]["fingerprint"] == machine(fleet, "b")[1]
    assert report["trust"]["waiting"] == 1
    shown = fleet.sync("b", "status").output
    assert "Secret title" not in shown and "untrusted_signature: 1" in shown


# ---------------------------------------------------------------- recall's source machine


def test_the_source_machine_is_read_from_the_signing_key_not_the_author_field(fleet):
    make(fleet, "a", "b")
    aid, _ = machine(fleet, "a")
    bid, _ = machine(fleet, "b")
    fleet.add("a", "From a")
    fleet.now("a")
    repo_a = fleet.outbox_dir("a")
    rel = next(p for p in fleet.tracked("a") if p.endswith(".md"))
    fleet.use("a")
    (repo_a / rel).write_text((repo_a / rel).read_text() + "\nmore\n")
    outbox._run_git(repo_a, ("add", "-A"))
    outbox._run_git(repo_a, ("commit", "-q", "-m", "edit"), env={"GIT_AUTHOR_EMAIL": f"host-{bid}@reflect-sync.invalid"})
    fleet.now("a")
    fleet.now("b")
    from reflect_kb import outbox_index

    fleet.use("b")
    assert "more" in (fleet.outbox_dir("b") / rel).read_text()
    assert outbox_index._source_host(fleet.outbox_dir("b"), rel) == aid   # a signed it, whatever the author field says


# ---------------------------------------------------------------- more rules


def trust_quietly(fleet: Fleet, who: str, target: str) -> None:
    """The owner confirmed target on who without the confirmation reaching anyone else."""
    tid, tfp = machine(fleet, target)
    path = fleet.state(who) / "sync" / "trust.json"
    data = json.loads(path.read_text()) if path.exists() else {"confirmed": {}, "revoked": {}}
    data["confirmed"][tfp] = tid
    path.write_text(json.dumps(data))


def test_not_trusting_a_machine_does_not_remove_its_notes_from_main(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    assert any(".md" in f for f in fleet.hub_files())
    assert fleet.now("b").exit_code == 0 and not has_note(fleet, "b")
    assert any(".md" in f for f in fleet.hub_files())                    # b's "no" is b's only
    empty = fleet.tmp / "no-signers"
    empty.write_text("")
    log = plain_git(fleet.hub, "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={empty}", "log", "main",
                    "--format=%s%x09%G?").splitlines()
    assert "sync: publish\tU" in log                                   # b published with something held back
    assert [row for row in log if row.split("\t")[1] not in ("G", "U")] == ["sync: root\tN"]


def test_a_clean_merge_by_a_machine_you_trust_does_not_make_an_untrusted_edit_trusted(fleet):
    make(fleet, "a", "m", "x", trusted=False)
    pair(fleet, "a", "m")
    fleet.add("x", "From x")
    fleet.now("x")
    trust_quietly(fleet, "m", "x")                                       # m trusts x, and nobody else has been told
    assert fleet.now("m").exit_code == 0 and has_note(fleet, "m", "From x")
    assert fleet.now("m").exit_code == 0
    assert fleet.now("a").exit_code == 0
    assert not has_note(fleet, "a", "From x")                            # m vouched in its own tree only
    assert waiting(fleet, "a") == 1


def test_a_commit_is_never_made_unsigned_when_the_key_is_gone(fleet):
    make(fleet, "a")
    fleet.use("a")
    before = plain_git(fleet.outbox_dir("a"), "rev-list", "--count", "HEAD").strip()
    shutil.rmtree(outbox.sync_dir() / "signing")
    fleet.add("a", "No key")
    assert plain_git(fleet.outbox_dir("a"), "rev-list", "--count", "HEAD").strip() == before
    assert not has_note(fleet, "a")
    assert "no signing key" in fleet.sync("a", "status").output
    assert fleet.sync("a", "init", "--local", str(fleet.outbox_dir("a"))).exit_code == 0     # makes a new key
    fleet.add("a", "With key")
    _, fp = machine(fleet, "a")
    assert has_note(fleet, "a", "With key")
    rows = signatures(fleet, "a")
    assert all(r[1] in ("G", "U") for r in rows[:-1]) and rows[0][2] == fp


def test_a_damaged_trust_list_stops_the_sync_and_is_never_read_as_empty(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    fleet.now("a")
    (fleet.state("b") / "sync" / "trust.json").write_text("{not json")
    result = fleet.now("b")
    assert result.exit_code == 1 and "stopped" in result.output
    assert not has_note(fleet, "b")
    assert "unreadable" in fleet.sync("b", "status").output


def test_a_host_file_that_is_not_well_formed_is_not_taken(fleet):
    make(fleet, "a", "b")
    repo = fleet.outbox_dir("a")
    (repo / "hosts" / ("e" * 16 + ".yaml")).write_text("id: nobody\nkey: not a key\n")
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "junk host file")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert "hosts/" + "e" * 16 + ".yaml" not in fleet.tracked("b")
    assert has_note(fleet, "b", "From a")


def test_the_trust_list_and_the_key_are_never_in_the_outbox_or_on_the_hub(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    for n in "aba":
        fleet.now(n)
    for files in (fleet.hub_files(), fleet.tracked("a"), fleet.tracked("b")):
        assert not [f for f in files if "trust" in f or f.endswith("key") or "signing" in f]


def test_confirming_cannot_be_scripted_even_with_the_right_fingerprint_on_stdin(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    fleet.now("b")
    aid, afp = machine(fleet, "a")
    fleet.use("b")
    done = CliRunner().invoke(cli, ["sync", "trust", aid], input=afp + "\n")      # a pipe, not a terminal
    assert done.exit_code == 2 and "terminal" in done.output
    assert hosts(fleet, "b")[aid]["state"] == "pending"


def test_an_untrusted_commit_cannot_change_a_host_file_this_machine_already_has(fleet):
    make(fleet, "a", "b", "x", trusted=False)
    pair(fleet, "a", "b")
    aid, afp = machine(fleet, "a")
    fleet.now("a")
    fleet.now("b")
    mine = plain_git(fleet.outbox_dir("b"), "show", f"HEAD:hosts/{aid}.yaml")
    fleet.now("x")                                                       # x sees a's host file
    repo = fleet.outbox_dir("x")
    xid, _ = machine(fleet, "x")
    (repo / "hosts" / f"{aid}.yaml").write_text((repo / "hosts" / f"{xid}.yaml").read_text().replace(xid, aid))
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "x claims a's id")
    assert fleet.now("x").exit_code == 0 and fleet.now("b").exit_code == 0
    assert plain_git(fleet.outbox_dir("b"), "show", f"HEAD:hosts/{aid}.yaml") == mine
    assert hosts(fleet, "b")[aid]["state"] == "trusted"


def test_a_commit_whose_text_was_changed_after_it_was_signed_is_not_taken(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "Real note")
    fleet.now("a")
    tip = plain_git(fleet.hub, "rev-parse", "main").strip()
    raw = plain_git(fleet.hub, "cat-file", "-p", tip)
    assert "gpgsig" in raw
    changed = raw.replace("sync: add", "sync: changed")                  # the signature is over the old text
    new = subprocess.run([shutil.which("git"), "-C", str(fleet.hub), "hash-object", "-t", "commit", "-w", "--stdin"],
                         input=changed, capture_output=True, text=True, check=True).stdout.strip()
    assert new != tip
    plain_git(fleet.hub, "update-ref", "refs/heads/main", new)
    assert fleet.now("b").exit_code == 0
    assert not has_note(fleet, "b", "Real note") and waiting(fleet, "b") == 1


def test_a_trusted_machine_cannot_replace_the_key_in_this_machines_own_host_file(fleet):
    make(fleet, "a", "b")
    aid, afp = machine(fleet, "a")
    fleet.now("a")
    fleet.now("b")
    stranger = fleet.tmp / "stranger2"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(stranger)], check=True)
    pub = " ".join((fleet.tmp / "stranger2.pub").read_text().split()[:2])
    repo = fleet.outbox_dir("b")
    (repo / "hosts" / f"{aid}.yaml").write_text(yaml.safe_dump({"id": aid, "key": pub}))
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "b swaps a's key")           # signed by b, who a trusts
    assert fleet.now("b").exit_code == 0 and fleet.now("a").exit_code == 0
    own = yaml.safe_load(plain_git(fleet.outbox_dir("a"), "show", f"HEAD:hosts/{aid}.yaml"))
    assert outbox_trust.fingerprint(own["key"]) == afp


# ---------------------------------------------------------------- what a merge wrote


def build_with_untrusted_c(fleet):
    """a and b trust each other; c is trusted by neither (c trusts both); one note of a is everywhere."""
    make(fleet, "a", "b")
    make(fleet, "c", trusted=False)
    ids = {n: machine(fleet, n) for n in "abc"}
    folder = fleet.state("c") / "sync"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "trust.json").write_text(json.dumps({"confirmed": {ids[m][1]: ids[m][0] for m in "ab"}, "revoked": {}}))
    fleet.add("a", "Kept note")
    for n in "abac":
        assert fleet.now(n).exit_code == 0
    assert md(fleet, "b") and md(fleet, "c")


def push_unsigned_merge(fleet, tree_of):
    """c pushes one merge commit nobody signed: parents main and another commit, the tree it is given."""
    repo = fleet.outbox_dir("c")
    fleet.use("c")
    plain_git(repo, "fetch", "-q", str(fleet.hub), "+refs/heads/main:refs/sync/main")
    main = plain_git(repo, "rev-parse", "refs/sync/main").strip()
    tree, second = tree_of(repo, main)
    sha = plain_git(repo, "commit-tree", tree, "-p", main, "-p", second, "-m", "sync: merge").strip()
    plain_git(repo, "push", "-q", str(fleet.hub), f"{sha}:refs/heads/main")


def test_an_untrusted_merge_cannot_delete_a_note(fleet):
    build_with_untrusted_c(fleet)
    before = md(fleet, "b")

    def tree_of(repo, main):
        root = plain_git(repo, "rev-list", "--max-parents=0", main).split()[0]
        return plain_git(repo, "rev-parse", root + "^{tree}").strip(), root

    push_unsigned_merge(fleet, tree_of)
    assert fleet.now("b").exit_code == 0
    assert md(fleet, "b") == before and has_note(fleet, "b", "Kept note")
    assert any(".md" in f for f in fleet.hub_files())                    # b's publish put the note back on main
    assert fleet.now("a").exit_code == 0 and has_note(fleet, "a", "Kept note")


def test_an_untrusted_merge_cannot_roll_a_note_back(fleet):
    build_with_untrusted_c(fleet)
    repo = fleet.outbox_dir("a")
    fleet.use("a")
    rel = md(fleet, "a")[0]
    old = plain_git(repo, "rev-parse", "HEAD").strip()
    (repo / rel).write_text((repo / rel).read_text() + "\nnewer text\n")
    plain_git(repo, "add", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "edit")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    assert "newer text" in (fleet.outbox_dir("b") / rel).read_text()

    def tree_of(repo, main):
        return plain_git(repo, "rev-parse", old + "^{tree}").strip(), old

    push_unsigned_merge(fleet, tree_of)
    assert fleet.now("b").exit_code == 0
    assert "newer text" in (fleet.outbox_dir("b") / rel).read_text()
    assert waiting(fleet, "b") >= 1


def test_an_honest_merge_by_an_untrusted_machine_is_still_taken(fleet):
    build_with_untrusted_c(fleet)
    fleet.add("a", "Second note")
    for n in "acb":                                    # c merges a's new note into its branch and publishes main
        assert fleet.now(n).exit_code == 0
    assert has_note(fleet, "b", "Second note")         # b trusts a, and c only merged: it wrote nothing
    assert waiting(fleet, "b") == 0
    merges = plain_git(fleet.outbox_dir("b"), "log", "--merges", "--format=%s").split("\n")
    assert any(m for m in merges)


def test_drop_notes_does_not_remove_a_note_the_machine_only_merged(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("a", "By a")
    for n in "abcabc":
        fleet.now(n)
    assert has_note(fleet, "c", "By a")
    bid, _ = machine(fleet, "b")
    assert fleet.sync("c", "revoke", bid, "--drop-notes").exit_code == 0
    assert has_note(fleet, "c", "By a")                 # b only carried it from a


def test_an_untrusted_merge_cannot_throw_away_an_edit_it_merged_in(fleet):
    build_with_untrusted_c(fleet)
    repo_a = fleet.outbox_dir("a")
    fleet.use("a")
    rel = md(fleet, "a")[0]
    (repo_a / rel).write_text((repo_a / rel).read_text() + "\nnot yet synced\n")
    plain_git(repo_a, "add", "--", rel)
    plain_git(repo_a, "commit", "-q", "-m", "edit")
    edit_commit = plain_git(repo_a, "rev-parse", "HEAD").strip()

    def tree_of(repo, main):
        plain_git(repo, "fetch", "-q", str(repo_a), "HEAD")                  # c has the edit's commit, not its text
        return plain_git(repo, "rev-parse", main + "^{tree}").strip(), edit_commit

    push_unsigned_merge(fleet, tree_of)                                      # main's tree, with the edit as a parent
    assert fleet.now("a").exit_code == 0
    assert "not yet synced" in (repo_a / rel).read_text()
