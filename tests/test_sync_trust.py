"""Slice 4a: signing and trust. Commits are signed with a key per machine; a machine merges main only when its tip is
signed by a key it trusts; it writes main only when its own key is part of main; the owner pins keys by typing
fingerprints; revoke follows machines. Local hubs only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

import pytest
import yaml
from click.testing import CliRunner
from test_sync_now import Fleet, fleet, md, plain_git, signing, two_machines  # noqa: F401  (fleet is a fixture)

from reflect_kb import outbox, outbox_hosts, outbox_sync, outbox_trust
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


def make(fleet: Fleet, *names: str, trusted: bool = True) -> None:
    """Initialised machines. trusted: every one is pinned on every other and confirmed in a signed commit
    (the state real pairing ends in); otherwise they know nobody."""
    fleet.auto_trust = False
    for n in names:
        fleet.make(n)
        fleet.init(n)
    if trusted:
        fleet.trust_everyone(list(names))


def signatures(fleet: Fleet, repo, ref: str = "HEAD") -> list[tuple[str, str, str]]:
    """(subject, git's signature status, key fingerprint) of every commit, newest first."""
    empty = fleet.tmp / "no-signers"
    empty.write_text("")
    out = plain_git(repo, "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={empty}", "log", ref,
                    "--format=%s%x09%G?%x09%GF")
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
    """The owner on machine who pins machine target by typing its fingerprint."""
    monkeypatch.setattr(sync_cli, "_interactive", lambda: tty)
    tid, tfp = machine(fleet, target)
    fleet.use(who)
    return CliRunner().invoke(cli, ["sync", "trust", tid], input=(typed if typed is not None else tfp) + "\n")


def has_note(fleet: Fleet, name: str, title_part: str = "") -> bool:
    repo = fleet.outbox_dir(name)
    return any(title_part in (repo / p).read_text() for p in md(fleet, name))


def hub_tip(fleet: Fleet) -> str:
    return plain_git(fleet.hub, "rev-parse", "main").strip()


def hub_log(fleet: Fleet, *args: str) -> list[str]:
    return plain_git(fleet.hub, "log", "main", *args).splitlines()


def join(fleet: Fleet, monkeypatch, new: str, via: str) -> None:
    """The owner adds machine new to a set that machine via is in: new pins via, via pins new (typed both ways),
    and after one sync on each side new may write main."""
    assert fleet.now(new).exit_code == 1                                # main's tip is not one it trusts yet
    assert trust(fleet, monkeypatch, new, via).exit_code == 0
    assert fleet.now(new).exit_code == 0                                # takes main; its key is not part of main yet
    assert fleet.now(via).exit_code == 0                                # via sees the new host file
    assert trust(fleet, monkeypatch, via, new).exit_code == 0
    assert fleet.now(via).exit_code == 0                                # publishes the confirmation
    assert fleet.now(new).exit_code == 0


def edit_note(fleet: Fleet, name: str, rel: str, extra: str) -> None:
    repo = fleet.outbox_dir(name)
    (repo / rel).write_text((repo / rel).read_text() + extra)
    plain_git(repo, "add", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "edit")


# ---------------------------------------------------------------- signing


def test_every_commit_after_the_shared_root_is_signed_with_this_machines_key(fleet):
    make(fleet, "a")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    _, fp = machine(fleet, "a")
    rows = signatures(fleet, fleet.outbox_dir("a"))
    assert rows[-1][0] == "sync: root" and rows[-1][1] == "N"          # the one commit every machine shares is not signed
    assert len(rows) >= 3
    for subject, status, fingerprint in rows[:-1]:
        assert status in ("G", "U") and fingerprint == fp, subject


def test_merge_and_publish_commits_are_signed_too(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    fleet.add("b", "From b")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    for name in ("a", "b"):
        assert [r[0] for r in signatures(fleet, fleet.outbox_dir(name)) if r[1] not in ("G", "U")] == ["sync: root"]
    assert [r for r in hub_log(fleet, "--format=%G?") if r not in ("G", "U", "N")] == []


def test_the_private_key_is_private_and_never_in_the_outbox(fleet):
    make(fleet, "a")
    fleet.use("a")
    folder = outbox.sync_dir() / "signing"
    assert (folder.stat().st_mode & 0o777) == 0o700
    assert ((folder / "key").stat().st_mode & 0o777) == 0o600
    assert not [p for p in fleet.tracked("a") if "key" == p.split("/")[-1] or "signing" in p or "trust" in p]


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


def test_the_fingerprint_is_the_one_ssh_keygen_prints(fleet):
    make(fleet, "a")
    fleet.use("a")
    pub = outbox.sync_dir() / "signing" / "key.pub"
    shown = subprocess.run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True, check=True).stdout.split()[1]
    assert outbox_trust.own_fingerprint() == shown


def test_the_host_file_is_committed_and_the_first_machine_puts_it_on_main(fleet):
    make(fleet, "a")
    hid, fp = machine(fleet, "a")
    assert fleet.now("a").exit_code == 0
    data = yaml.safe_load(plain_git(fleet.hub, "show", f"main:hosts/{hid}.yaml"))
    assert data["id"] == hid and outbox_trust.fingerprint(data["key"]) == fp


def test_no_ssh_agent_is_ever_used(fleet, monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", str(fleet.tmp / "agent.sock"))
    assert "SSH_AUTH_SOCK" not in outbox._git_env()
    make(fleet, "a")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0


def test_only_a_plain_ed25519_key_line_is_a_key(fleet):
    make(fleet, "a")
    fleet.use("a")
    good = outbox_trust.public_key()
    assert outbox_trust.fingerprint(good)
    zero = "hosts/" + "0" * 16 + ".yaml"
    assert outbox_trust.parse_host_file(zero, f"id: '{'0' * 16}'\nkey: {good}\n")
    for bad in ("ssh-rsa " + good.split()[1], "ssh-ed25519 AAAA", "ssh-ed25519", "", good.replace("A", "!", 3)):
        assert outbox_trust.fingerprint(bad) is None, bad
    for text in (f"id: '{'0' * 16}'\nkey: {good} comment\n", f"id: '{'1' * 16}'\nkey: {good}\n",
                 f"id: '{'0' * 16}'\nkey: {good}\nextra: 1\n", "- not a mapping\n", "x" * 5000):
        assert outbox_trust.parse_host_file(zero, text) is None
    assert outbox_trust.parse_host_file("hosts/../x.yaml", f"id: x\nkey: {good}\n") is None


# ---------------------------------------------------------------- the tip rule


def test_the_first_machine_publishes_main_and_can_publish_again(fleet):
    make(fleet, "a")
    fleet.add("a", "One")
    assert fleet.now("a").exit_code == 0
    first = hub_tip(fleet)
    fleet.add("a", "Two")
    assert fleet.now("a").exit_code == 0
    assert hub_tip(fleet) != first
    assert outbox_trust._is_ancestor(fleet.hub, first, "main")
    assert len([f for f in fleet.hub_files() if f.endswith(".md")]) == 2


def test_a_machine_takes_nothing_when_main_was_written_by_a_key_it_does_not_trust(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    tip = hub_tip(fleet)
    before = plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD")
    result = fleet.now("b")
    aid, _afp = machine(fleet, "a")
    assert result.exit_code == 1 and "does not trust" in result.output and f"machine {aid}" in result.output
    assert not has_note(fleet, "b")
    assert plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD") == before        # nothing changed here
    assert hub_tip(fleet) == tip                                                    # nothing published to main
    assert f"host/{machine(fleet, 'b')[0]}" in plain_git(fleet.hub, "branch", "--list").replace("*", "")   # its branch went
    assert hosts(fleet, "b")[aid]["state"] == "pending"


def test_pinning_the_key_makes_main_mergeable(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    fleet.now("b")
    aid, _ = machine(fleet, "a")
    done = trust(fleet, monkeypatch, "b", "a")
    assert done.exit_code == 0, done.output
    assert hosts(fleet, "b")[aid]["state"] == "trusted"
    assert fleet.now("b").exit_code == 0 and has_note(fleet, "b", "From a")


def test_a_machine_that_is_not_part_of_main_yet_pushes_only_its_branch(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    fleet.now("b")
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0
    fleet.add("b", "From b")
    tip = hub_tip(fleet)
    result = fleet.now("b")
    assert result.exit_code == 0 and "not part of main yet" in result.output
    assert hub_tip(fleet) == tip and has_note(fleet, "b", "From a")
    assert "documents/" in plain_git(fleet.hub, "ls-tree", "-r", "--name-only", f"host/{machine(fleet, 'b')[0]}")


@pytest.mark.parametrize("count", [2, 3])
def test_machines_join_one_by_one_and_each_may_then_write_main(fleet, monkeypatch, count):
    names = "abc"[:count]
    make(fleet, *names, trusted=False)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    for new in names[1:]:
        join(fleet, monkeypatch, new, "a")
    for n in names[1:]:
        fleet.add(n, f"From {n}")
        assert fleet.now(n).exit_code == 0
    for n in names:
        assert fleet.now(n).exit_code == 0
    for n in names:
        assert all(has_note(fleet, n, f"From {m}") for m in names)


def test_a_key_confirmed_by_a_trusted_machine_is_trusted_without_typing_it(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")
    join(fleet, monkeypatch, "c", "a")                                  # c typed a, never b
    fleet.add("b", "From b")
    assert fleet.now("b").exit_code == 0 and fleet.now("c").exit_code == 0
    assert has_note(fleet, "c", "From b")
    assert hosts(fleet, "c")[machine(fleet, "b")[0]]["state"] == "trusted"


def test_a_confirmation_without_a_host_file_naming_the_key_counts_for_nothing(fleet):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.trust_everyone(["a", "b"])
    fleet.add("a", "From a")
    fleet.now("a")
    cid, cfp = machine(fleet, "c")
    fleet.use("a")
    outbox._run_git(fleet.outbox_dir("a"), ("commit", "-q", "--allow-empty", "-m", "sync: confirm a machine", "-m",
                                            f"Sync-Confirm: {cid} {cfp}"))     # no host file of c in main's tree
    assert fleet.now("a").exit_code == 0
    plain_git(fleet.outbox_dir("b"), "fetch", "-q", str(fleet.hub), "+refs/heads/main:refs/sync/main")
    fleet.use("b")
    assert any(t[1:3] == (cid, cfp) for t in outbox_trust._trailers(fleet.outbox_dir("b"), ["refs/sync/main"])[0])
    assert cfp not in outbox_trust.trust_state(fleet.outbox_dir("b"), ["refs/sync/main"]).ok


def other_key_for(fleet: Fleet, host: str) -> tuple[str, str]:
    """(host file text, fingerprint) of a second key made up for machine id host."""
    key = fleet.tmp / f"other-key-{host}"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)], check=True, capture_output=True)
    public = " ".join(key.with_suffix(".pub").read_text().split()[:2])
    return yaml.safe_dump({"id": host, "key": public}, sort_keys=True), outbox_trust.fingerprint(public) or ""


def confirm_in(fleet: Fleet, name: str, host: str, text: str, fp: str, *, trailer: bool = True) -> str:
    """Machine name commits host's host file with text, with a signed confirmation of fp unless trailer is False."""
    fleet.use(name)
    repo = fleet.outbox_dir(name)
    (repo / outbox_trust.HOSTS_DIR).mkdir(exist_ok=True)
    (repo / outbox_trust.HOSTS_DIR / f"{host}.yaml").write_text(text)
    outbox._run_git(repo, ("add", "--", f"{outbox_trust.HOSTS_DIR}/{host}.yaml"))
    message = ("-m", "sync: confirm a machine", "-m", f"Sync-Confirm: {host} {fp}") if trailer else ("-m", "host file")
    outbox._run_git(repo, ("commit", "-q", "--allow-empty", *message))
    return plain_git(repo, "rev-parse", "HEAD").strip()


def two_keys_for_c(fleet: Fleet, *, second_first: bool = False) -> tuple[str, str, str]:
    """b confirms c's real key and a second, made-up key for c's id, in either order; afterwards b's HEAD holds the file
    of the key confirmed first and refs/sync/hosts/<c> the other, so b has seen both. (c id, real fp, other fp)"""
    make(fleet, "a", "b", "c", trusted=False)
    fleet.trust_everyone(["a", "b"])
    cid, cfp = machine(fleet, "c")
    real = (fleet.outbox_dir("c") / outbox_trust.HOSTS_DIR / f"{cid}.yaml").read_text()
    other, ofp = other_key_for(fleet, cid)
    first, second = ((other, ofp), (real, cfp)) if second_first else ((real, cfp), (other, ofp))
    confirm_in(fleet, "b", cid, *first)
    side = confirm_in(fleet, "b", cid, *second)
    plain_git(fleet.outbox_dir("b"), "update-ref", f"{outbox_trust.HOST_REFS}/{cid}", side)
    confirm_in(fleet, "b", cid, first[0], first[1], trailer=False)
    return cid, cfp, ofp


@pytest.mark.parametrize("second_first", [False, True])
def test_an_id_confirmed_with_two_keys_trusts_neither_whichever_came_first(fleet, second_first):
    cid, cfp, ofp = two_keys_for_c(fleet, second_first=second_first)
    fleet.use("b")
    state = outbox_trust.trust_state(fleet.outbox_dir("b"))
    assert cfp not in state.ok and ofp not in state.ok
    assert state.conflicted == {cid}


def test_a_second_key_for_an_id_pinned_here_counts_for_nothing(fleet):
    cid, cfp, ofp = two_keys_for_c(fleet, second_first=True)
    fleet.use("b")
    data = outbox_trust.load_trust()
    data["confirmed"][cfp] = cid                                         # the owner typed c's real key here
    outbox_trust.save_trust(data)
    state = outbox_trust.trust_state(fleet.outbox_dir("b"))
    assert state.ok.get(cfp) == cid and ofp not in state.ok and not state.conflicted


def test_a_revoke_of_one_of_two_keys_never_gives_the_id_to_the_other(fleet):
    cid, cfp, ofp = two_keys_for_c(fleet)
    fleet.use("b")
    outbox._run_git(fleet.outbox_dir("b"), ("commit", "-q", "--allow-empty", "-m", "sync: revoke a machine", "-m",
                                            f"Sync-Revoke: {cid} {cfp}"))
    state = outbox_trust.trust_state(fleet.outbox_dir("b"))
    assert ofp not in state.ok and cfp in state.revoked


@pytest.mark.parametrize("x_first", [False, True])
def test_a_key_confirmed_for_two_ids_counts_for_neither(fleet, x_first):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.trust_everyone(["a", "b"])
    cid, cfp = machine(fleet, "c")
    real = (fleet.outbox_dir("c") / outbox_trust.HOSTS_DIR / f"{cid}.yaml").read_text()
    xid = ("1" if cid[0] == "0" else "0") + cid[1:]                    # another id, same key
    as_x = real.replace(cid, xid)
    order = [(xid, as_x), (cid, real)] if x_first else [(cid, real), (xid, as_x)]
    for host, text in order:
        confirm_in(fleet, "b", host, text, cfp)
    fleet.use("b")
    state = outbox_trust.trust_state(fleet.outbox_dir("b"))
    assert cfp not in state.ok


@pytest.mark.parametrize("extra", ["second_key", "second_id"])
def test_revokes_are_read_before_ids_are_left_out(fleet, monkeypatch, extra):
    make(fleet, "a", "c", "d", "r", trusted=False)
    fleet.add("a", "One")
    fleet.now("a")
    for n in "crd":
        join(fleet, monkeypatch, n, "a")
    assert fleet.now("d").exit_code == 0 and fleet.now("c").exit_code == 0
    cid, cfp = machine(fleet, "c")
    rid, rfp = machine(fleet, "r")
    assert fleet.sync("c", "revoke", rid).exit_code == 0
    assert fleet.now("c").exit_code == 0
    fleet.use("r")
    repo = fleet.outbox_dir("r")
    plain_git(repo, "fetch", "-q", str(fleet.hub), "main")
    plain_git(repo, "checkout", "-q", "-B", "next", "FETCH_HEAD")
    hosts_dir = repo / outbox_trust.HOSTS_DIR
    if extra == "second_key":
        text, fp = other_key_for(fleet, cid)
        (hosts_dir / f"{cid}.yaml").write_text(text)
        trailer = f"Sync-Confirm: {cid} {fp}"
    else:
        xid = ("1" if cid[0] == "0" else "0") + cid[1:]
        (hosts_dir / f"{xid}.yaml").write_text((hosts_dir / f"{cid}.yaml").read_text().replace(cid, xid))
        trailer = f"Sync-Confirm: {xid} {cfp}"
    note = next(p for p in fleet.tracked("r") if p.endswith(".md"))
    (repo / note).write_text((repo / note).read_text() + "\nMARK-R\n")
    plain_git(repo, "add", "-A")
    outbox._run_git(repo, ("commit", "-q", "-m", "more", "-m", trailer))
    plain_git(repo, "push", "-q", str(fleet.hub), "HEAD:refs/heads/main")
    fleet.now("d")
    fleet.use("d")
    assert rfp not in outbox_trust.trust_state(fleet.outbox_dir("d"), ["refs/sync/quarantine/main"]).ok
    assert not any("MARK-R" in (fleet.outbox_dir("d") / p).read_text() for p in fleet.tracked("d") if p.endswith(".md"))


def test_every_id_a_counted_revoke_names_is_closed(fleet):
    cid, cfp, ofp = two_keys_for_c(fleet)
    fleet.use("b")
    repo = fleet.outbox_dir("b")
    xid = ("1" if cid[0] == "0" else "0") + cid[1:]
    for host in (cid, xid):                                  # one key revoked under two ids
        outbox._run_git(repo, ("commit", "-q", "--allow-empty", "-m", "sync: revoke a machine", "-m", f"Sync-Revoke: {host} {ofp}"))
    state = outbox_trust.trust_state(repo)
    assert cfp not in state.ok and ofp in state.revoked
    plain_git(repo, "reset", "-q", "--hard", "HEAD~2")
    for host in (xid, cid):                                  # the other order
        outbox._run_git(repo, ("commit", "-q", "--allow-empty", "-m", "sync: revoke a machine", "-m", f"Sync-Revoke: {host} {ofp}"))
    assert cfp not in outbox_trust.trust_state(repo).ok


def test_sync_hosts_names_an_id_with_two_keys_and_the_way_out(fleet):
    cid, _cfp, _ofp = two_keys_for_c(fleet)
    out = fleet.sync("b", "hosts").output
    assert any(line.startswith(cid) and "two keys" in line for line in out.splitlines())
    assert "sync rekey" in out


def host_list(fleet: Fleet, name: str) -> list[dict]:
    out = fleet.sync(name, "hosts", "--json").output
    return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]["hosts"]


def two_keys_rows(fleet: Fleet, name: str) -> set[str]:
    return {r["id"] for r in host_list(fleet, name) if r["state"] == "two keys"}


def test_sync_hosts_shows_two_ids_that_share_a_key_and_trust_is_unchanged(fleet):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.trust_everyone(["a", "b"])
    cid, cfp = machine(fleet, "c")
    real = (fleet.outbox_dir("c") / outbox_trust.HOSTS_DIR / f"{cid}.yaml").read_text()
    xid = ("1" if cid[0] == "0" else "0") + cid[1:]
    confirm_in(fleet, "b", cid, real, cfp)
    confirm_in(fleet, "b", xid, real.replace(cid, xid), cfp)
    fleet.use("b")
    state = outbox_trust.trust_state(fleet.outbox_dir("b"))
    assert cfp not in state.ok and not state.conflicted
    assert two_keys_rows(fleet, "b") == {cid, xid}
    out = fleet.sync("b", "hosts").output
    assert "revoke the old id" in out and "both stay trusted" in out


def test_sync_hosts_shows_an_id_a_revoke_named_with_another_key(fleet):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.trust_everyone(["a", "b"])
    cid, cfp = machine(fleet, "c")
    confirm_in(fleet, "b", cid, (fleet.outbox_dir("c") / outbox_trust.HOSTS_DIR / f"{cid}.yaml").read_text(), cfp)
    _text, ofp = other_key_for(fleet, cid)
    fleet.use("b")
    outbox._run_git(fleet.outbox_dir("b"), ("commit", "-q", "--allow-empty", "-m", "sync: revoke a machine", "-m",
                                            f"Sync-Revoke: {cid} {ofp}"))
    assert cfp not in outbox_trust.trust_state(fleet.outbox_dir("b")).ok
    assert two_keys_rows(fleet, "b") == {cid}


def test_a_pinned_id_is_not_shown_as_two_keys(fleet):
    cid, cfp, _ofp = two_keys_for_c(fleet)
    fleet.use("b")
    data = outbox_trust.load_trust()
    data["confirmed"][cfp] = cid
    outbox_trust.save_trust(data)
    rows = [r for r in host_list(fleet, "b") if r["id"] == cid]
    assert {r["fingerprint"]: r["state"] for r in rows}[cfp] == "trusted"
    assert not any(r["state"] == "two keys" for r in rows)


def test_the_owner_cannot_give_a_trusted_id_a_second_key(fleet):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.trust_everyone(["a", "b"])
    cid, cfp = machine(fleet, "c")
    confirm_in(fleet, "b", cid, (fleet.outbox_dir("c") / outbox_trust.HOSTS_DIR / f"{cid}.yaml").read_text(), cfp)
    other, ofp = other_key_for(fleet, cid)
    side = confirm_in(fleet, "b", cid, other, ofp, trailer=False)
    plain_git(fleet.outbox_dir("b"), "update-ref", f"{outbox_trust.HOST_REFS}/{cid}", side)
    plain_git(fleet.outbox_dir("b"), "reset", "-q", "--hard", "HEAD~1")
    fleet.use("b")
    with pytest.raises(outbox_trust.TrustError, match="already has a trusted or revoked key"):
        outbox_hosts.confirm_host(fleet.outbox_dir("b"), cid, ofp)
    assert ofp not in outbox_trust.load_trust()["confirmed"]


def push_unsigned_merge(fleet, tree_of):
    """c pushes one merge commit nobody signed: parents main and another commit, the tree it is given."""
    repo = fleet.outbox_dir("c")
    fleet.use("c")
    plain_git(repo, "fetch", "-q", str(fleet.hub), "+refs/heads/main:refs/sync/main")
    main = plain_git(repo, "rev-parse", "refs/sync/main").strip()
    tree, second = tree_of(repo, main)
    sha = plain_git(repo, "commit-tree", tree, "-p", main, "-p", second, "-m", "sync: merge").strip()
    plain_git(repo, "push", "-q", str(fleet.hub), f"{sha}:refs/heads/main")


def attacked(fleet):
    make(fleet, "a", "b")
    make(fleet, "c", trusted=False)
    fleet.add("a", "Kept note")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    assert md(fleet, "b")


@pytest.mark.parametrize("attack", ["delete", "roll back", "rename"])
def test_a_merge_commit_nobody_trusted_changes_nothing(fleet, attack):
    attacked(fleet)
    rel = md(fleet, "b")[0]
    old = plain_git(fleet.outbox_dir("a"), "rev-parse", "HEAD").strip()
    edit_note(fleet, "a", rel, "\nnewer text\n")
    for n in "aba":
        assert fleet.now(n).exit_code == 0

    def tree_of(repo, main):
        root = plain_git(repo, "rev-list", "--max-parents=0", main).split()[0]
        if attack == "delete":
            return plain_git(repo, "rev-parse", root + "^{tree}").strip(), root
        if attack == "roll back":
            return plain_git(repo, "rev-parse", old + "^{tree}").strip(), old
        env = {"GIT_INDEX_FILE": str(fleet.tmp / "attack-index")}
        subprocess.run([shutil.which("git"), "-C", str(repo), "read-tree", main], env={**os.environ, **env}, check=True)
        blob = plain_git(repo, "rev-parse", f"{main}:{rel}").strip()
        for args in (("update-index", "--force-remove", rel),
                     ("update-index", "--add", "--cacheinfo", f"100644,{blob},documents/renamed.md")):
            subprocess.run([shutil.which("git"), "-C", str(repo), *args], env={**os.environ, **env}, check=True)
        tree = subprocess.run([shutil.which("git"), "-C", str(repo), "write-tree"], env={**os.environ, **env},
                              capture_output=True, text=True, check=True).stdout.strip()
        return tree, root

    before = {p: (fleet.outbox_dir("b") / p).read_text() for p in md(fleet, "b")}
    push_unsigned_merge(fleet, tree_of)
    result = fleet.now("b")
    assert result.exit_code == 1 and "does not trust" in result.output
    assert {p: (fleet.outbox_dir("b") / p).read_text() for p in md(fleet, "b")} == before
    assert "newer text" in (fleet.outbox_dir("b") / rel).read_text()


def test_an_untrusted_tip_on_top_of_a_trusted_one_closes_main_until_the_owner_removes_the_access(fleet):
    attacked(fleet)
    fleet.now("c")                                                      # c's branch (and host file) reach the hub
    good = hub_tip(fleet)
    repo = fleet.outbox_dir("c")
    fleet.use("c")
    plain_git(repo, "fetch", "-q", str(fleet.hub), "+refs/heads/main:refs/sync/main")
    tree = plain_git(repo, "rev-parse", "refs/sync/main^{tree}").strip()
    new = plain_git(repo, *signing(fleet, "c"), "commit-tree", "-S", tree, "-p", "refs/sync/main", "-m", "c writes main").strip()
    plain_git(repo, "push", "-q", str(fleet.hub), f"{new}:refs/heads/main")        # c signed it: with its own key, which b does not trust
    fleet.add("a", "After")
    assert fleet.now("a").exit_code == 1 and fleet.now("b").exit_code == 1
    assert "machine " + machine(fleet, "c")[0] in fleet.now("b").output
    plain_git(fleet.hub, "update-ref", "refs/heads/main", good)                    # the owner takes c's access and puts main back
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert has_note(fleet, "b", "After")


def test_a_machine_confirmed_after_a_replayed_main_still_puts_main_back(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.add("a", "One")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")
    old = hub_tip(fleet)                                                 # a main from before c was confirmed
    join(fleet, monkeypatch, "c", "a")
    fleet.add("c", "From c")
    assert fleet.now("c").exit_code == 0
    fleet.use("c")
    accepted = outbox_trust.accepted_main()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", old)                     # a replay of an older, signed main
    result = fleet.now("c")
    assert result.exit_code == 0 and "not part of main" not in result.output
    assert outbox_trust._is_ancestor(fleet.hub, accepted, hub_tip(fleet))          # c put main back


def test_an_older_signed_main_changes_nothing_here_and_main_catches_up(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "One")
    fleet.now("a")
    old = hub_tip(fleet)
    fleet.add("a", "Two")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    fleet.use("b")
    accepted = outbox_trust.accepted_main()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", old)                     # a replay of an older, signed main
    head = plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD")
    assert fleet.now("b").exit_code == 0
    assert has_note(fleet, "b", "One") and has_note(fleet, "b", "Two")
    assert outbox_trust._is_ancestor(fleet.outbox_dir("b"), head.strip(), "HEAD")
    assert len([f for f in fleet.hub_files() if f.endswith(".md")]) == 2           # what main lost came back
    assert plain_git(fleet.outbox_dir("b"), "rev-parse", "refs/sync/main").strip() == accepted


def test_two_machines_publishing_at_the_same_time_end_with_the_same_main(fleet, monkeypatch):
    from reflect_kb import outbox_sync

    make(fleet, "a", "b")
    fleet.add("a", "From a")
    fleet.add("b", "From b")
    real = outbox_sync._transfer
    seen = []

    def a_goes_first(repo, op, hub, *refspecs, **kw):
        if op == "push" and any(r.endswith(":refs/heads/main") for r in refspecs) and not seen:
            seen.append(1)
            assert fleet.now("a").exit_code == 0                                  # a publishes between b's fetch and push
            fleet.use("b")
        return real(repo, op, hub, *refspecs, **kw)

    fleet.now("a")
    with monkeypatch.context() as patch:
        patch.setattr(outbox_sync, "_transfer", a_goes_first)
        assert fleet.now("b").exit_code == 0
    assert fleet.now("a").exit_code == 0
    assert has_note(fleet, "a", "From b") and has_note(fleet, "b", "From a")


# ---------------------------------------------------------------- typing a fingerprint


def test_a_typed_fingerprint_that_does_not_match_confirms_nothing(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.now("a")
    fleet.now("b")
    aid, _ = machine(fleet, "a")
    assert trust(fleet, monkeypatch, "b", "a", typed="SHA256:nope").exit_code == 2
    assert hosts(fleet, "b")[aid]["state"] == "pending"


def test_confirming_needs_a_terminal(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.now("a")
    fleet.now("b")
    done = trust(fleet, monkeypatch, "b", "a", tty=False)
    assert done.exit_code == 2 and "terminal" in done.output


def test_confirming_cannot_be_scripted_even_with_the_right_fingerprint_on_stdin(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.now("a")
    fleet.now("b")
    aid, afp = machine(fleet, "a")
    fleet.use("b")
    done = CliRunner().invoke(cli, ["sync", "trust", aid], input=afp + "\n")      # a pipe, not a terminal
    assert done.exit_code == 2 and "terminal" in done.output
    assert hosts(fleet, "b")[aid]["state"] == "pending"


def test_trusting_an_unknown_machine_is_refused(fleet, monkeypatch):
    make(fleet, "a", trusted=False)
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("a")
    assert CliRunner().invoke(cli, ["sync", "trust", "0" * 16], input="x\n").exit_code == 2


def test_a_confirmation_that_failed_halfway_is_finished_by_running_it_again(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.now("a")
    fleet.now("b")
    aid, _ = machine(fleet, "a")
    with monkeypatch.context() as patch:
        patch.setattr(outbox_hosts, "save_trust", lambda *a: (_ for _ in ()).throw(OSError("disk")))
        monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
        fleet.use("b")
        done = CliRunner().invoke(cli, ["sync", "trust", aid], input=machine(fleet, "a")[1] + "\n")
        fleet.use("b")
        assert done.exit_code != 0
    assert hosts(fleet, "b")[aid]["state"] == "pending"
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0
    assert hosts(fleet, "b")[aid]["state"] == "trusted"
    assert len(plain_git(fleet.outbox_dir("b"), "log", "--grep=^Sync-Confirm", "--format=%H").split()) == 1


def test_a_confirmation_is_published_even_when_the_tree_did_not_change(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.now("a")
    fleet.now("b")                                                       # b's host file reaches a's fetched branches
    bid, _ = machine(fleet, "b")
    repo = fleet.outbox_dir("a")
    fleet.use("a")
    (repo / "hosts").mkdir(exist_ok=True)
    (repo / "hosts" / f"{bid}.yaml").write_text((fleet.outbox_dir("b") / "hosts" / f"{bid}.yaml").read_text())
    plain_git(repo, "add", "--", f"hosts/{bid}.yaml")
    plain_git(repo, "commit", "-q", "-m", "host file of b, no confirmation yet")
    fleet.now("a")
    assert trust(fleet, monkeypatch, "a", "b").exit_code == 0            # the tree is the same: only the trailer is new
    assert fleet.now("a").exit_code == 0
    assert any(line.startswith("Sync-Confirm: " + bid) for line in hub_log(fleet, "--format=%b"))


# ---------------------------------------------------------------- host files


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
    plain_git(repo, "commit", "-q", "-m", "b swaps a's key")
    assert fleet.now("b").exit_code == 0 and fleet.now("a").exit_code == 0
    own = yaml.safe_load(plain_git(fleet.outbox_dir("a"), "show", f"HEAD:hosts/{aid}.yaml"))
    assert outbox_trust.fingerprint(own["key"]) == afp
    rows = json.JSONDecoder().raw_decode((out := fleet.sync("a", "hosts", "--json").output)[out.index("{"):])[0]["hosts"]
    assert {r["fingerprint"]: r["state"] for r in rows if r["id"] == aid}[afp] == "this machine"


def test_a_host_file_that_is_not_well_formed_is_not_taken(fleet):
    make(fleet, "a", "b")
    repo = fleet.outbox_dir("a")
    (repo / "hosts" / ("e" * 16 + ".yaml")).write_text("id: nobody\nkey: not a key\n")
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "junk host file")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert "hosts/" + "e" * 16 + ".yaml" not in fleet.tracked("b") and has_note(fleet, "b", "From a")


# ---------------------------------------------------------------- revoke


def test_revoke_stops_merging_a_main_that_machine_wrote_and_says_so(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "Before")
    for n in "aba":
        fleet.now(n)
    bid, _ = machine(fleet, "b")
    done = fleet.sync("a", "revoke", bid)
    assert done.exit_code == 0, done.output
    assert "does not stop" in done.output and "remove its key" in done.output.lower()
    assert has_note(fleet, "a", "Before")                                # notes stay without --drop-notes
    fleet.add("b", "After")
    assert fleet.now("b").exit_code == 0                                 # b still has access and publishes
    result = fleet.now("a")
    assert result.exit_code == 1 and "does not trust" in result.output and not has_note(fleet, "a", "After")
    assert hosts(fleet, "a")[bid]["state"] == "revoked"


def test_a_revoke_reaches_a_machine_that_trusts_the_one_that_revoked(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")
    join(fleet, monkeypatch, "c", "a")
    bid, _ = machine(fleet, "b")
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    assert fleet.now("a").exit_code == 0                                 # the Sync-Revoke commit goes out
    assert fleet.now("c").exit_code == 0
    fleet.add("b", "After")
    assert fleet.now("b").exit_code == 0
    result = fleet.now("c")                                              # c never revoked b itself
    assert result.exit_code == 1 and "does not trust" in result.output and not has_note(fleet, "c", "After")


def test_revoke_lists_the_machines_trusted_only_through_it_and_stops(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")
    join(fleet, monkeypatch, "c", "b")                                   # a knows c only through b
    fleet.now("a")
    bid, _ = machine(fleet, "b")
    cid, _ = machine(fleet, "c")
    assert hosts(fleet, "a")[cid]["state"] == "trusted"
    refused = fleet.sync("a", "revoke", bid)
    assert refused.exit_code == 2 and cid in refused.output and "--anyway" in refused.output
    assert hosts(fleet, "a")[bid]["state"] == "trusted"                  # nothing changed
    assert trust(fleet, monkeypatch, "a", "c").exit_code == 0            # pin c first
    done = fleet.sync("a", "revoke", bid)
    assert done.exit_code == 0 and hosts(fleet, "a")[cid]["state"] == "trusted"


def test_revoke_anyway_drops_the_dependants_to_pending_and_says_so(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")
    join(fleet, monkeypatch, "c", "b")
    fleet.now("a")
    bid, _ = machine(fleet, "b")
    cid, _ = machine(fleet, "c")
    done = fleet.sync("a", "revoke", bid, "--anyway")
    assert done.exit_code == 0 and cid in done.output and "pending" in done.output
    assert hosts(fleet, "a")[cid]["state"] == "pending"


def test_a_revoke_that_failed_halfway_is_finished_by_running_it_again(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.now("a")
    fleet.now("b")
    bid, _ = machine(fleet, "b")
    with monkeypatch.context() as patch:
        patch.setattr(outbox_hosts, "save_trust", lambda *a: (_ for _ in ()).throw(OSError("disk")))
        fleet.use("a")
        assert CliRunner().invoke(cli, ["sync", "revoke", bid]).exit_code != 0
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    assert hosts(fleet, "a")[bid]["state"] == "revoked"
    assert len(plain_git(fleet.outbox_dir("a"), "log", "--grep=^Sync-Revoke", "--format=%H").split()) == 1
    assert plain_git(fleet.outbox_dir("a"), "status", "--porcelain").strip() == ""


def test_revoke_refuses_this_machine_and_unknown_ids(fleet):
    make(fleet, "a", "b")
    aid, _ = machine(fleet, "a")
    assert fleet.sync("a", "revoke", aid).exit_code == 2
    assert fleet.sync("a", "revoke", "f" * 16).exit_code == 2
    assert fleet.sync("a", "revoke", "../x").exit_code == 2


@pytest.mark.parametrize("flag", ["--drop-notes", "--drop"])
def test_drop_notes_removes_what_that_machine_added_and_keeps_what_another_trusted_machine_wrote_since(fleet, flag):
    make(fleet, "a", "b", "c")
    fleet.add("a", "Started by a alone")
    fleet.add("a", "Started by a")
    fleet.add("b", "Started by b")
    for n in "abcabc":
        fleet.now(n)
    first = next(p for p in md(fleet, "b") if "Started by a\n" in (fleet.outbox_dir("b") / p).read_text() + "\n")
    other = next(p for p in md(fleet, "b") if "Started by b" in (fleet.outbox_dir("b") / p).read_text())
    edit_note(fleet, "b", first, "\nb added to a's note\n")                   # a's note, edited since by b
    edit_note(fleet, "a", other, "\na added to b's note\n")                   # b's note, edited by a
    for n in "bcabc":
        fleet.now(n)
    aid, _ = machine(fleet, "a")
    bid, _ = machine(fleet, "b")
    done = fleet.sync("c", "revoke", aid, flag)
    assert done.exit_code == 0, done.output
    assert not has_note(fleet, "c", "Started by a alone")                     # only a ever wrote it
    assert has_note(fleet, "c", "b added to a's note") and has_note(fleet, "c", "Started by b")
    assert f"kept: 1 note(s) edited since by machine {bid}" in done.output and "does not stop" in done.output
    fleet.now("c")
    fleet.now("b")
    assert not has_note(fleet, "b", "Started by a alone") and has_note(fleet, "b", "Started by b")   # the removal travels


def test_drop_notes_does_not_remove_a_note_the_machine_only_carried(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("c", "Started by c")
    for n in "cabcab":
        fleet.now(n)
    assert has_note(fleet, "a", "Started by c")
    aid, _ = machine(fleet, "a")
    assert fleet.sync("b", "revoke", aid, "--drop-notes").exit_code == 0
    assert has_note(fleet, "b", "Started by c")


# ---------------------------------------------------------------- failing safe


def test_a_pgp_signature_never_starts_gpg_and_is_not_trusted(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    fleet.now("a")
    marker = fleet.tmp / "gpg-ran"
    for name in ("gpg", "gpgsm"):
        script = fleet.tmp / "bin" / name
        script.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
        script.chmod(0o755)
    raw = plain_git(fleet.hub, "cat-file", "-p", hub_tip(fleet))
    start, end = raw.index("gpgsig "), raw.index("-----END SSH SIGNATURE-----") + len("-----END SSH SIGNATURE-----")
    forged = raw[:start] + "gpgsig -----BEGIN PGP SIGNATURE-----\n \n iQEzBAABCAAdFiEE\n =abcd\n -----END PGP SIGNATURE-----" + raw[end:]
    new = subprocess.run([shutil.which("git"), "-C", str(fleet.hub), "hash-object", "-t", "commit", "-w", "--stdin"],
                         input=forged, capture_output=True, text=True, check=True).stdout.strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", new)
    result = fleet.now("b")
    assert result.exit_code == 1 and "does not trust" in result.output
    assert not marker.exists()


def test_the_key_a_commit_names_is_read_from_a_sha256_signature_header_too(fleet):
    make(fleet, "a")
    fleet.add("a", "From a")
    fleet.now("a")
    _aid, afp = machine(fleet, "a")
    tip = hub_tip(fleet)
    raw = plain_git(fleet.hub, "cat-file", "-p", tip)
    start, end = raw.index("gpgsig "), raw.index("-----END SSH SIGNATURE-----") + len("-----END SSH SIGNATURE-----")

    def commit(text: str) -> str:
        return subprocess.run([shutil.which("git"), "-C", str(fleet.hub), "hash-object", "-t", "commit", "-w", "--stdin"],
                              input=text, capture_output=True, text=True, check=True).stdout.strip()

    only_sha256 = commit(raw[:start] + "gpgsig-sha256" + raw[start + len("gpgsig"):])
    other = "\ngpgsig-sha256 -----BEGIN SSH SIGNATURE-----\n U1NIU0lHAAAAAQ==\n -----END SSH SIGNATURE-----"
    both = commit(raw[:end] + other + raw[end:])           # gpgsig comes first and wins
    assert outbox_trust._embedded_keys(fleet.hub, [tip, only_sha256, both]) == {tip: afp, only_sha256: afp, both: afp}


def test_a_missing_or_damaged_trust_list_stops_the_sync_and_never_trusts_again(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    fleet.now("a")
    bid, _ = machine(fleet, "b")
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    path = fleet.state("a") / "sync" / "trust.json"
    path.write_text("{not json")
    result = fleet.now("a")
    assert result.exit_code == 2 and "trust list" in result.output
    assert "missing or unreadable" in fleet.sync("a", "status").output
    os.unlink(path)                                                      # the test's own scratch file
    result = fleet.now("a")
    assert result.exit_code == 2 and "trust list" in result.output


def test_no_key_says_so_before_anything_is_fetched(fleet):
    make(fleet, "a")
    fleet.use("a")
    shutil.rmtree(outbox.sync_dir() / "signing")
    calls = len(fleet.git_calls())
    result = fleet.now("a")
    assert result.exit_code == 2 and "reflect sync init" in result.output
    assert not [c for c in fleet.git_calls()[calls:] if " fetch " in f" {c} " or " push " in f" {c} "]


def test_a_git_command_that_fails_while_checking_stops_the_sync(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    fleet.now("a")
    real = outbox_trust.git

    def broken(repo, *args, **kw):
        if args and args[0] == "rev-list":
            raise outbox.OutboxError("git rev-list failed")
        return real(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_trust, "git", broken)
        result = fleet.now("b")
    assert result.exit_code == 2 and not has_note(fleet, "b")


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
    rows = signatures(fleet, fleet.outbox_dir("a"))
    assert all(r[1] in ("G", "U") for r in rows[:-1]) and rows[0][2] == fp


def test_status_shows_counts_and_the_key_but_no_names(fleet):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "Secret title here")
    fleet.now("a")
    fleet.now("b")
    report = fleet.status("b")
    assert report["signing"]["fingerprint"] == machine(fleet, "b")[1]
    assert report["trust"] == {"trusted": 0, "revoked": 0, "damaged": False}
    assert "Secret title" not in fleet.sync("b", "status").output


# ---------------------------------------------------------------- recall's source machine


def test_the_source_machine_is_the_one_whose_key_signed_the_first_commit_of_the_note(fleet):
    make(fleet, "a", "b", "c")
    aid, _ = machine(fleet, "a")
    bid, _ = machine(fleet, "b")
    fleet.add("a", "From a")
    rel = None
    for n in "abc":
        fleet.now(n)
    rel = md(fleet, "b")[0]
    fleet.use("b")
    repo = fleet.outbox_dir("b")
    (repo / rel).write_text((repo / rel).read_text() + "\nmore\n")
    outbox._run_git(repo, ("add", "-A"))
    outbox._run_git(repo, ("commit", "-q", "-m", "edit"), env={"GIT_AUTHOR_EMAIL": f"host-{aid}@reflect-sync.invalid"})
    for n in "bca":
        fleet.now(n)
    from reflect_kb import outbox_index

    fleet.use("c")
    assert "more" in (fleet.outbox_dir("c") / rel).read_text()
    assert outbox_trust.source_hosts(fleet.outbox_dir("c"), [rel])[rel] == aid        # a started it, whatever b's edit or any author says
    assert aid != bid


# ---------------------------------------------------------------- cost


def test_the_trust_check_on_5000_notes_and_2000_signed_commits_takes_seconds(fleet):
    make(fleet, "a", "b")
    fleet.now("a")
    hub = fleet.hub
    stream = ["commit refs/heads/big\ncommitter t <t@t> 1700000000 +0000\ndata 1\nc\nfrom refs/heads/main\n"]
    for k in range(5000):
        text = f"---\nuid: U{k:07d}\ntitle: Note {k}\n---\n\nbody {k}\n"
        stream.append(f"M 100644 inline documents/note-{k}.md\ndata {len(text)}\n{text}\n")
    subprocess.run([shutil.which("git"), "-C", str(hub), "fast-import", "--quiet"], input="".join(stream), text=True, check=True)
    base = plain_git(hub, "rev-parse", "big").strip()
    tree = plain_git(hub, "rev-parse", "big^{tree}").strip()
    parent = base
    for c in range(2000):                                                      # every commit really signed by a
        parent = plain_git(hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", parent, "-m", f"c{c}").strip()
    tip = plain_git(hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", parent, "-m", "a publishes").strip()
    plain_git(hub, "update-ref", "refs/heads/main", tip)
    assert int(plain_git(hub, "rev-list", "--count", "main").strip()) > 2000
    repo = fleet.outbox_dir("b")
    plain_git(repo, "fetch", "-q", str(hub), "+refs/heads/main:refs/sync/main")
    fleet.use("b")
    data = json.loads((outbox.sync_dir() / "trust.json").read_text())
    data["accepted"] = base                                                    # b last accepted main before the 2000 commits
    (outbox.sync_dir() / "trust.json").write_text(json.dumps(data))
    started = time.perf_counter()
    verdict = outbox_trust.judge_tip(repo, "refs/sync/main")
    assert verdict.trusted, verdict.reason
    assert outbox_hosts.host_rows(repo) is not None
    assert time.perf_counter() - started < 10


def test_notes_are_read_for_the_index_with_one_git_process_and_need_no_trust_list_when_all_are_local(fleet):
    from reflect_kb import outbox_index

    make(fleet, "a")
    for n in range(40):
        fleet.add("a", f"Local {n}")
    fleet.use("a")
    os.unlink(outbox.sync_dir() / "trust.json")                                # an outbox from before signing has no list
    before = len(fleet.git_calls())
    assert outbox_index.incoming_docs(fleet.outbox_dir("a"), fleet.kb("a")) == []
    assert len(fleet.git_calls()) - before < 5


def test_an_honest_revoke_does_not_lock_out_a_machine_that_had_not_taken_the_old_commits(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")
    for n in "abca":                                                           # c is a member too, but does not sync with b's note
        pass
    join(fleet, monkeypatch, "c", "a")
    fleet.add("b", "Old note of b")
    assert fleet.now("b").exit_code == 0                                       # b writes main, c has not taken it
    assert fleet.now("a").exit_code == 0
    bid, _ = machine(fleet, "b")
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    assert fleet.now("a").exit_code == 0
    result = fleet.now("c")                                                    # c meets b's commits for the first time, after the revoke
    assert result.exit_code == 0, result.output
    assert has_note(fleet, "c", "Old note of b")


def test_a_machine_dropped_by_a_revoke_does_not_close_main_for_the_others(fleet, monkeypatch):
    make(fleet, "a", "b", "c", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")
    assert fleet.now("c").exit_code == 1                                       # c joins through b, and also trusts a
    assert trust(fleet, monkeypatch, "c", "b").exit_code == 0 and trust(fleet, monkeypatch, "c", "a").exit_code == 0
    assert fleet.now("c").exit_code == 0                                       # only its branch goes: its key is not part of main
    assert fleet.now("b").exit_code == 0
    assert trust(fleet, monkeypatch, "b", "c").exit_code == 0
    assert fleet.now("b").exit_code == 0                                       # b confirms c in main
    assert fleet.now("a").exit_code == 0                                       # main's last commit is a's; a knows c only through b
    cid, bid = machine(fleet, "c")[0], machine(fleet, "b")[0]
    assert hosts(fleet, "a")[cid]["state"] == "trusted"
    assert fleet.sync("a", "revoke", bid, "--anyway").exit_code == 0
    assert fleet.now("a").exit_code == 0                                       # a revoked b itself: it stays part of main
    fleet.add("c", "From c")
    tip = hub_tip(fleet)
    result = fleet.now("c")                                                    # c follows a's revoke: b's confirmation of c is gone
    assert result.exit_code == 0 and "not part of main yet" in result.output
    assert hub_tip(fleet) == tip


def test_a_drop_notes_that_was_killed_after_the_removal_is_finished_by_running_it_again(fleet, monkeypatch):
    make(fleet, "a", "b", "c")
    fleet.add("a", "Started by a")
    for n in "abcabc":
        fleet.now(n)
    aid, _ = machine(fleet, "a")
    real = outbox_hosts.git

    def die_at_the_commit(repo, *args, **kw):
        if args and args[0] == "commit" and "-m" in args and "sync: drop what a revoked machine added" in args:
            raise outbox.OutboxError("killed")
        return real(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_hosts, "git", die_at_the_commit)
        assert fleet.sync("c", "revoke", aid, "--drop-notes").exit_code == 2
    assert plain_git(fleet.outbox_dir("c"), "status", "--porcelain").strip() == ""
    done = fleet.sync("c", "revoke", aid, "--drop-notes")
    assert done.exit_code == 0 and not has_note(fleet, "c", "Started by a")


def tree_with(fleet, repo, base: str, rel: str, text: str) -> str:
    """The tree of base with one file added, built in a scratch index."""
    git = shutil.which("git")
    env = {**os.environ, "GIT_INDEX_FILE": str(fleet.tmp / "scratch-index"), "GIT_CONFIG_GLOBAL": os.devnull}
    run = lambda *a, **k: subprocess.run([git, "-C", str(repo), *a], env=env, check=True, capture_output=True, text=True, **k)  # noqa: E731
    run("read-tree", base)
    blob = run("hash-object", "-w", "--stdin", input=text).stdout.strip()
    run("update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}")
    return run("write-tree").stdout.strip()


def test_a_confirmation_signed_by_a_key_nobody_trusts_counts_for_nothing(fleet):
    make(fleet, "a", "b")
    make(fleet, "x", "y", trusted=False)
    fleet.add("a", "From a")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    yid, yfp = machine(fleet, "y")
    repo = fleet.outbox_dir("x")
    fleet.use("x")
    plain_git(repo, "fetch", "-q", str(fleet.hub), "+refs/heads/main:refs/sync/main")
    tree = tree_with(fleet, repo, "refs/sync/main", f"hosts/{yid}.yaml", (fleet.outbox_dir("y") / "hosts" / f"{yid}.yaml").read_text())
    first = plain_git(repo, *signing(fleet, "x"), "commit-tree", "-S", tree, "-p", "refs/sync/main", "-m", "x confirms y", "-m",
                      f"Sync-Confirm: {yid} {yfp}").strip()
    second = plain_git(repo, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", first, "-m", "a builds on it").strip()
    plain_git(repo, "push", "-q", str(fleet.hub), f"{second}:refs/heads/main")      # a trusted tip over x's confirmation
    assert fleet.now("b").exit_code == 0                                            # b trusts a: the tip is fine
    fleet.use("b")
    assert any(t[1:3] == (yid, yfp) for t in outbox_trust._trailers(fleet.outbox_dir("b"), ["HEAD"])[0])
    assert yfp not in outbox_trust.trust_state(fleet.outbox_dir("b")).ok            # but x's word makes y no friend
    assert hosts(fleet, "b")[yid]["state"] == "pending"


def test_a_confirmation_naming_this_machines_own_id_with_another_key_is_not_taken(fleet):
    make(fleet, "a", "b")
    aid, _afp = machine(fleet, "a")
    fleet.add("a", "From a")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    stranger = fleet.tmp / "stranger3"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(stranger)], check=True)
    pub = " ".join((fleet.tmp / "stranger3.pub").read_text().split()[:2])
    fp = outbox_trust.fingerprint(pub)
    repo = fleet.outbox_dir("b")
    fleet.use("b")
    (repo / "hosts" / f"{aid}.yaml").write_text(yaml.safe_dump({"id": aid, "key": pub}))
    plain_git(repo, "add", "--", f"hosts/{aid}.yaml")
    outbox._run_git(repo, ("commit", "-q", "-m", "b names a second key for a", "-m", f"Sync-Confirm: {aid} {fp}"))
    for n in "ba":
        assert fleet.now(n).exit_code == 0
    fleet.use("a")
    assert fp not in outbox_trust.trust_state(fleet.outbox_dir("a")).ok


def test_a_commit_that_fails_leaves_the_trust_list_and_the_outbox_as_they_were(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.now("a")
    fleet.now("b")
    aid, afp = machine(fleet, "a")
    real = outbox_hosts.git

    def no_commit(repo, *args, **kw):
        if args and args[0] == "commit":
            raise outbox.OutboxError("git commit failed")
        return real(repo, *args, **kw)

    head = plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD")
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    with monkeypatch.context() as patch:
        patch.setattr(outbox_hosts, "git", no_commit)
        fleet.use("b")
        done = CliRunner().invoke(cli, ["sync", "trust", aid], input=afp + "\n")
    assert done.exit_code == 2
    assert hosts(fleet, "b")[aid]["state"] == "pending"                          # the list is written after the commit
    assert plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD") == head
    assert plain_git(fleet.outbox_dir("b"), "status", "--porcelain").strip() == ""
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0


def test_a_revoke_whose_commit_fails_leaves_the_machine_trusted_and_the_index_clean(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.now("a")
    fleet.now("b")
    bid, _ = machine(fleet, "b")
    real = outbox_hosts.git

    def no_commit(repo, *args, **kw):
        if args and args[0] == "commit":
            raise outbox.OutboxError("git commit failed")
        return real(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_hosts, "git", no_commit)
        assert fleet.sync("a", "revoke", bid).exit_code == 2
    assert hosts(fleet, "a")[bid]["state"] == "trusted"
    assert plain_git(fleet.outbox_dir("a"), "status", "--porcelain").strip() == ""
    assert fleet.sync("a", "revoke", bid).exit_code == 0


def test_a_commit_that_adds_nothing_to_the_tree_still_reaches_main_when_something_is_held_back(fleet):
    fleet.auto_trust = False
    fleet.make("a", exclude="secretproj")
    fleet.make("b")
    for n in "ab":
        fleet.init(n)
    fleet.trust_everyone(["a", "b"])
    fleet.add("b", "Secret", project="secretproj")
    assert fleet.now("b").exit_code == 0 and fleet.now("a").exit_code == 0       # a holds the secret project back
    assert fleet.status("a")["sync"]["dropped"] >= 1
    fleet.use("a")
    outbox._run_git(fleet.outbox_dir("a"), ("commit", "-q", "--allow-empty", "-m", "marker commit"))
    assert fleet.now("a").exit_code == 0
    assert "marker commit" in hub_log(fleet, "--format=%s")


# ---------------------------------------------------------------- main only moves forward


def test_a_main_rewritten_from_before_a_revoke_is_refused_even_under_a_trusted_tip(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("a", "From a")
    for n in "abcab":
        assert fleet.now(n).exit_code == 0
    old = hub_tip(fleet)
    cid, _ = machine(fleet, "c")
    assert fleet.sync("a", "revoke", cid).exit_code == 0
    assert fleet.now("a").exit_code == 0                                         # main now holds the Sync-Revoke
    tree = plain_git(fleet.hub, "rev-parse", old + "^{tree}").strip()
    forked = plain_git(fleet.hub, *signing(fleet, "c"), "commit-tree", "-S", tree, "-p", old, "-m", "c forks main").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", forked)                # c still has write access: a forced push
    assert fleet.now("b").exit_code == 0                                         # b never heard of the revoke and trusts c
    laundered = hub_tip(fleet)
    assert laundered != forked                                                   # b published on top of the fork
    result = fleet.now("a")
    assert result.exit_code == 1 and "did not move forward" in result.output     # a's main must descend from the one it accepted
    assert not plain_git(fleet.outbox_dir("a"), "merge-base", "--is-ancestor", laundered, "HEAD", check=False) == "x"


def test_a_main_that_was_deleted_is_a_rewrite_for_a_machine_that_had_one(fleet):
    make(fleet, "a", "b")
    make(fleet, "n", trusted=False)
    fleet.add("a", "From a")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    plain_git(fleet.hub, "update-ref", "-d", "refs/heads/main")                  # someone with write access deletes main
    assert fleet.now("a").exit_code == 1
    fleet.now("n")                                                               # n never accepted a main: it may start one
    assert "main" in plain_git(fleet.hub, "branch", "--list", "main")
    for name in "ab":
        assert fleet.now(name).exit_code == 1                                    # n's new main is not a forward move (nor trusted)
        assert has_note(fleet, name, "From a")


def test_a_passed_on_revoke_never_applies_to_this_machines_own_key(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    for n in "aba":
        fleet.now(n)
    bid, _ = machine(fleet, "b")
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0                                         # b reads a's revoke of b and carries on
    fleet.add("b", "From b")
    assert fleet.now("b").exit_code == 0 and hub_tip(fleet) == plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD").strip()


def test_a_commit_of_a_revoked_key_inside_a_trusted_tip_is_refused(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("a", "From a")
    for n in "abca":
        assert fleet.now(n).exit_code == 0
    cid, _ = machine(fleet, "c")
    assert fleet.sync("a", "revoke", cid).exit_code == 0
    assert fleet.now("a").exit_code == 0
    base = hub_tip(fleet)
    tree = plain_git(fleet.hub, "rev-parse", base + "^{tree}").strip()
    by_c = plain_git(fleet.hub, *signing(fleet, "c"), "commit-tree", "-S", tree, "-p", base, "-m", "c, after the revoke").strip()
    top = plain_git(fleet.hub, *signing(fleet, "b"), "commit-tree", "-S", tree, "-p", by_c, "-m", "b builds on it").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", top)
    result = fleet.now("a")                                                      # the tip is b's, trusted and descends from main
    assert result.exit_code == 1 and "signed by a key revoked here" in result.output


def test_a_commit_that_is_not_signed_by_this_machine_is_never_pushed_to_main(fleet):
    make(fleet, "a")
    fleet.add("a", "One")
    assert fleet.now("a").exit_code == 0
    tip = hub_tip(fleet)
    (fleet.outbox_dir("a") / "documents" / "stray.md").write_text("---\nuid: S\ntitle: stray\n---\n\nbody\n")
    plain_git(fleet.outbox_dir("a"), "add", "-A")
    unsigned_commit(fleet.outbox_dir("a"), "not signed")
    result = fleet.now("a")
    assert result.exit_code == 1 and "not signed by this machine's key" in result.output
    assert hub_tip(fleet) == tip


# ---------------------------------------------------------------- the last round: a revoked key stays revoked, main moves forward


def test_a_machine_comes_back_with_a_new_id_and_key_on_a_new_branch(fleet, monkeypatch):
    make(fleet, "a", "b", "c")
    fleet.add("a", "From a")
    for n in "abcaba":
        assert fleet.now(n).exit_code == 0
    old_id, old_fp = machine(fleet, "b")
    assert fleet.sync("a", "revoke", old_id).exit_code == 0
    assert fleet.now("a").exit_code == 0 and fleet.now("c").exit_code == 0
    refused = trust(fleet, monkeypatch, "a", "b")                                   # the old key, typed again
    assert refused.exit_code == 2 and "rekey" in refused.output
    fleet.add("b", "Not shared yet")                                                # a note b has not synced
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("b")
    done = CliRunner().invoke(cli, ["sync", "rekey"])
    assert done.exit_code == 0, done.output
    new_id, new_fp = machine(fleet, "b")
    assert new_id != old_id and new_fp != old_fp and new_id in done.output and new_fp in done.output
    repo = fleet.outbox_dir("b")
    assert plain_git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == f"host/{new_id}"
    assert plain_git(repo, "rev-list", "--count", f"HEAD", f"^{outbox_trust.accepted_main()}").strip() == "1"   # one commit on the last main
    assert has_note(fleet, "b", "Not shared yet") and has_note(fleet, "b", "From a")
    assert any((outbox.sync_dir() / "signing").glob("old-*"))                       # the old pair is moved aside, never deleted
    assert fleet.now("b").exit_code == 0 and not has_note(fleet, "a", "Not shared yet")   # only its branch goes: the new id is unknown
    branches = plain_git(fleet.hub, "branch", "--list").replace("*", "").split()
    assert f"host/{old_id}" in branches and f"host/{new_id}" in branches            # the old branch stays as it is
    assert fleet.now("a").exit_code == 0
    assert trust(fleet, monkeypatch, "a", "b").exit_code == 0                       # the owner trusts the new id on a
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    assert has_note(fleet, "a", "Not shared yet")                                   # b is part of main now
    assert fleet.now("c").exit_code == 0 and has_note(fleet, "c", "Not shared yet") # c follows without typing it


def test_a_lost_trust_list_means_the_machine_starts_again_as_a_new_one_through_rekey(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("b")
    old_id = outbox.host_id()
    path = outbox.sync_dir() / "trust.json"
    os.unlink(path)                                                              # the test's own scratch file
    assert fleet.sync("b", "init", "--local", str(fleet.outbox_dir("b"))).exit_code == 2     # init does not start a list again
    assert not path.exists()
    assert fleet.now("b").exit_code == 2                                         # and the sync stays stopped
    fleet.use("b")
    done = CliRunner().invoke(cli, ["sync", "rekey"])
    assert done.exit_code == 0, done.output
    assert outbox.host_id() != old_id
    assert json.loads(path.read_text()) == {"confirmed": {}, "revoked": {}, "accepted": ""}   # nothing is trusted until typed
    assert has_note(fleet, "b", "From a")                                        # notes stay
    parent = plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD^").strip()
    assert parent == plain_git(fleet.outbox_dir("b"), "rev-list", "--max-parents=0", "HEAD").split()[0]   # from the shared root


def test_a_machine_confirmed_only_by_a_machine_that_is_no_longer_trusted_is_not_part_of_main(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "From a")
    fleet.now("a")
    join(fleet, monkeypatch, "b", "a")                                              # a confirmed b; b has commits in main too
    fleet.add("b", "From b")
    assert fleet.now("b").exit_code == 0
    fleet.use("b")
    repo = fleet.outbox_dir("b")
    plain_git(repo, "fetch", "-q", str(fleet.hub), "+refs/heads/main:refs/sync/main")
    assert outbox_trust._own_key_in(repo, "refs/sync/main", outbox_trust.trust_state(repo, ["refs/sync/main"]))
    aid, afp = machine(fleet, "a")
    fleet.use("b")
    data = json.loads((outbox.sync_dir() / "trust.json").read_text())
    data["confirmed"].pop(afp, None)
    data["revoked"][afp] = aid                                                      # b no longer trusts a, who confirmed it
    (outbox.sync_dir() / "trust.json").write_text(json.dumps(data))
    assert not outbox_trust._own_key_in(repo, "refs/sync/main", outbox_trust.trust_state(repo, ["refs/sync/main"]))


def test_catching_up_with_the_own_branch_keeps_on_main_what_this_machine_does_not_take(fleet, monkeypatch):
    # the sender is a machine without the check before a push: this test is about what the receiver does
    monkeypatch.setattr(outbox_sync, "_judge_new_content", lambda *a, **k: {})
    fleet.auto_trust = False
    fleet.make("a", exclude="secretproj")
    fleet.init("a")
    fleet.trust_everyone(["a"])
    fleet.add("a", "Plain note")
    assert fleet.now("a").exit_code == 0
    older = plain_git(fleet.outbox_dir("a"), "rev-parse", "HEAD").strip()
    repo = fleet.outbox_dir("a")
    note = next(p for p in fleet.tracked("a") if p.endswith(".md"))
    secret = (repo / note).read_text().replace("Plain note", "Secret note") + "\nproject: secretproj\n"
    (repo / "documents" / "secret-note.md").write_text(secret.replace("---\n", "---\nproject: secretproj\n", 1))
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "a note from a project that was excluded later")
    assert fleet.now("a").exit_code == 0
    assert "documents/secret-note.md" in fleet.hub_files()
    plain_git(repo, "reset", "-q", "--hard", older)                                 # restored from a backup
    assert fleet.now("a").exit_code == 0
    assert "documents/secret-note.md" in fleet.hub_files()                          # main keeps it: a local "no" removes nothing for all


def test_rekey_needs_a_terminal(fleet):
    make(fleet, "a")
    fleet.use("a")
    before = outbox_trust.own_fingerprint()
    done = CliRunner().invoke(cli, ["sync", "rekey"])
    assert done.exit_code == 2 and "terminal" in done.output and outbox_trust.own_fingerprint() == before


def test_a_machine_that_may_not_write_main_does_not_move_accepted_back_either(fleet):
    make(fleet, "a", "b")
    make(fleet, "c", trusted=False)
    ids = {n: machine(fleet, n) for n in "ab"}
    (fleet.state("c") / "sync" / "trust.json").write_text(
        json.dumps({"confirmed": {ids[m][1]: ids[m][0] for m in "ab"}, "revoked": {}, "accepted": ""}))
    fleet.add("a", "One")
    fleet.now("a")
    old = hub_tip(fleet)
    fleet.add("a", "Two")
    fleet.now("a")
    assert fleet.now("c").exit_code == 0
    fleet.use("c")
    accepted = outbox_trust.accepted_main()
    assert accepted != old
    plain_git(fleet.hub, "update-ref", "refs/heads/main", old)                      # a replay: c may not write main, so it stops early
    fleet.now("c")
    fleet.use("c")
    assert outbox_trust.accepted_main() == accepted


def test_main_is_open_again_when_the_revoked_machine_wrote_nothing_new(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("a", "From a")
    for n in "abca":
        fleet.now(n)
    fleet.add("b", "From b")
    assert fleet.now("b").exit_code == 0
    b_tip = hub_tip(fleet)                                                         # main's last commit is b's
    assert fleet.now("a").exit_code == 0                                           # a accepts it (and publishes on top)
    bid, _ = machine(fleet, "b")
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    plain_git(fleet.hub, "update-ref", "refs/heads/main", b_tip)                   # main is b's last commit again: nothing new
    fleet.add("a", "After the revoke")
    assert fleet.now("a").exit_code == 0                                           # a may publish on top, whoever signed the tip
    assert has_note(fleet, "a", "After the revoke") and has_note(fleet, "a", "From b")
    assert len([f for f in fleet.hub_files() if f.endswith(".md")]) == 3


def test_a_machine_restored_from_a_backup_catches_up_with_its_own_branch_on_the_hub(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    fleet.add("a", "One")
    assert fleet.now("a").exit_code == 0
    fleet.now("b")
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0
    assert fleet.now("b").exit_code == 0                                            # b takes main; its key is not part of main yet
    older = plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD").strip()
    fleet.add("b", "Two")
    assert fleet.now("b").exit_code == 0                                            # only b's branch carries "Two"
    plain_git(fleet.outbox_dir("b"), "reset", "-q", "--hard", older)                # the backup is older than the hub's copy
    assert not has_note(fleet, "b", "Two")
    result = fleet.now("b")
    assert result.exit_code == 0, result.output
    assert has_note(fleet, "b", "Two")



def test_a_revoke_by_a_trusted_machine_is_followed_even_for_a_key_pinned_here(fleet, monkeypatch):
    make(fleet, "a", "b", "c")
    fleet.add("a", "From a")
    for n in "abca":
        fleet.now(n)
    cid, _ = machine(fleet, "c")
    assert fleet.sync("a", "revoke", cid).exit_code == 0
    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0                                         # b pinned c itself, and follows a's revoke
    assert hosts(fleet, "b")[cid]["state"] == "revoked"
    fleet.add("c", "From c")
    assert fleet.now("c").exit_code == 0
    refused = fleet.now("b")
    assert refused.exit_code == 1 and "does not trust" in refused.output and not has_note(fleet, "b", "From c")
    assert trust(fleet, monkeypatch, "b", "c").exit_code == 2                    # and it stays revoked



def test_a_followed_revoke_stays_when_the_machine_that_revoked_is_revoked_later(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("a", "N")
    for n in "abca":
        assert fleet.now(n).exit_code == 0
    ids = {n: machine(fleet, n) for n in "abc"}
    assert fleet.sync("a", "revoke", ids["b"][0], "--anyway").exit_code == 0
    assert fleet.now("a").exit_code == 0 and fleet.now("c").exit_code == 0       # c follows a's revoke of b
    fleet.use("c")
    assert ids["b"][1] not in outbox_trust.trust_state(fleet.outbox_dir("c")).ok
    assert fleet.sync("c", "revoke", ids["a"][0], "--anyway").exit_code == 0     # an old laptop is retired: a is revoked on c
    fleet.use("c")
    assert ids["b"][1] not in outbox_trust.trust_state(fleet.outbox_dir("c")).ok
    assert hosts(fleet, "c")[ids["b"][0]]["state"] == "revoked"



def test_a_batch_read_that_fails_partway_stops_the_sync_and_nothing_untrusted_gets_in(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "One")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    fleet.add("a", "Two")
    assert fleet.now("a").exit_code == 0                                           # b has new commits to check
    real = outbox.git

    def breaks_halfway(repo, *args, **kw):
        done = real(repo, *args, **kw)
        if args[:2] == ("cat-file", "--batch"):
            return subprocess.CompletedProcess(done.args, 128, done.stdout[: len(done.stdout) // 2], done.stderr)
        return done

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "git", breaks_halfway)
        result = fleet.now("b")
    assert result.exit_code == 2 and "nothing was checked" in result.output
    assert not has_note(fleet, "b", "Two")


def test_an_empty_accepted_mark_skips_no_check(fleet):
    make(fleet, "a", "b", "c")
    fleet.add("a", "From a")
    for n in "abcab":
        assert fleet.now(n).exit_code == 0
    old = hub_tip(fleet)
    cid, _ = machine(fleet, "c")
    assert fleet.sync("a", "revoke", cid).exit_code == 0
    assert fleet.now("a").exit_code == 0
    fleet.use("a")
    path = outbox.sync_dir() / "trust.json"
    data = json.loads(path.read_text())
    data["accepted"] = ""                                                        # a mark that says "nothing accepted"
    path.write_text(json.dumps(data))
    tree = plain_git(fleet.hub, "rev-parse", old + "^{tree}").strip()
    forked = plain_git(fleet.hub, *signing(fleet, "c"), "commit-tree", "-S", tree, "-p", old, "-m", "c forks main").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", forked)
    assert fleet.now("b").exit_code == 0                                         # b is behind and publishes on top of the fork
    result = fleet.now("a")
    assert result.exit_code == 1 and "key revoked here" in result.output         # the revoked-key check runs without a mark too


def test_a_revoke_that_was_followed_stays_out_after_the_list_is_lost_and_the_machine_starts_again(fleet, monkeypatch):
    make(fleet, "a", "b", "c")
    fleet.add("a", "From a")
    for n in "abca":
        assert fleet.now(n).exit_code == 0
    bid, _ = machine(fleet, "b")
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    assert fleet.now("a").exit_code == 0 and fleet.now("c").exit_code == 0         # c follows a's revoke of b
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("c")
    os.unlink(outbox.sync_dir() / "trust.json")                                  # c loses its list ...
    assert CliRunner().invoke(cli, ["sync", "rekey"]).exit_code == 0             # ... and starts again as a new machine
    assert fleet.now("c").exit_code == 1                                         # it trusts nobody: a is a stranger now
    assert trust(fleet, monkeypatch, "c", "a").exit_code == 0                    # the owner types a's fingerprint again
    assert fleet.now("c").exit_code == 0
    fleet.add("b", "From b after the revoke")
    assert fleet.now("b").exit_code == 0                                         # b still has access and writes main
    result = fleet.now("c")
    assert result.exit_code == 1 and not has_note(fleet, "c", "From b after the revoke")   # a's revoke is read from the history




def test_a_batch_that_answers_missing_for_every_commit_stops_the_sync(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "One")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    fleet.add("a", "Two")
    assert fleet.now("a").exit_code == 0
    real = outbox.git

    def says_missing(repo, *args, **kw):
        if args[:2] == ("cat-file", "--batch"):
            asked = kw["input"].decode().split()
            return subprocess.CompletedProcess(args, 0, "".join(f"{s} missing\n" for s in asked).encode(), "")
        return real(repo, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "git", says_missing)
        result = fleet.now("b")
    assert result.exit_code == 2 and "could not be read" in result.output and not has_note(fleet, "b", "Two")


def test_a_machine_that_revoked_its_only_confirmer_stays_part_of_main(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    for n in "aba":
        assert fleet.now(n).exit_code == 0
    bid, _ = machine(fleet, "b")
    assert fleet.sync("a", "revoke", bid).exit_code == 0
    fleet.add("a", "After the revoke")
    assert fleet.now("a").exit_code == 0
    assert "After the revoke" in "".join(plain_git(fleet.hub, "show", f"main:{p}") for p in fleet.hub_files() if p.endswith(".md"))
