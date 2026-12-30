"""Slice 4b, part three: sync join, sync leave, and the advice a rekeyed machine keeps about keys it revoked (#104).
Every hub is a local bare repository."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys

import pytest
from click.testing import CliRunner
from test_sync_now import fleet, md, plain_git, signing  # noqa: F401  (fleet is a fixture)
from test_sync_trust import machine, make, trust

from reflect_kb import outbox, outbox_hosts, outbox_sync, outbox_trust
from reflect_kb.cli import sync_cli
from reflect_kb.cli.learnings_cli import cli

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git")


def join_cli(fleet, monkeypatch, name, typed, *args, tty=True, hub=None):
    monkeypatch.setattr(sync_cli, "_interactive", lambda: tty)
    fleet.use(name)
    return CliRunner().invoke(cli, ["sync", "join", "--hub", str(hub or fleet.hub), "--no-reindex", *args], input=typed + "\n")


def repo_of(fleet, name):
    fleet.use(name)
    return outbox.outbox_repo()


def trust_list(fleet, name) -> dict:
    return json.loads((fleet.state(name) / "sync" / "trust.json").read_text())


def two_in_a_set(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    fleet.make("c")                                                        # a machine that never ran sync init
    (fleet.kb("c") / "documents").mkdir(exist_ok=True)
    (fleet.kb("c") / "documents" / "mine.md").write_text("---\ntitle: Mine\n---\n\nmy own note\n")


# ---------------------------------------------------------------- join


def test_join_trusts_nobody_until_the_fingerprint_of_a_machine_is_typed(fleet, monkeypatch):
    two_in_a_set(fleet)
    result = join_cli(fleet, monkeypatch, "c", "SHA256:" + "A" * 43)
    assert result.exit_code == 2 and "no machine seen on the hub has that fingerprint" in result.output
    assert trust_list(fleet, "c")["confirmed"] == {}
    aid, afp = machine(fleet, "a")
    again = join_cli(fleet, monkeypatch, "c", afp)                           # the run can be repeated
    assert again.exit_code == 0, again.output
    assert set(trust_list(fleet, "c")["confirmed"]) == {afp}


def test_join_takes_the_notes_waits_for_a_confirmation_then_writes_main(fleet, monkeypatch):
    two_in_a_set(fleet)
    aid, afp = machine(fleet, "a")
    done = join_cli(fleet, monkeypatch, "c", afp)
    assert done.exit_code == 0, done.output
    assert f"trusted machine {aid}" in done.output and "Owner's checklist" in done.output
    repo = repo_of(fleet, "c")
    assert any("From a" in (repo / p).read_text() for p in plain_git(repo, "ls-tree", "-r", "--name-only", "HEAD").split() if p.endswith(".md"))
    cid, cfp = machine(fleet, "c")
    assert cfp not in (plain_git(fleet.hub, "show", "main:hosts/" + cid + ".yaml", check=False) or "")      # not part of main yet
    assert fleet.now("a").exit_code == 0                                     # a sees c's host file
    assert trust(fleet, monkeypatch, "a", "c").exit_code == 0
    assert fleet.now("a").exit_code == 0
    assert fleet.now("c").exit_code == 0
    fleet.add("c", "From c")
    assert fleet.now("c").exit_code == 0
    assert "From c" in plain_git(fleet.hub, "grep", "-l", "From c", "main", check=False) or plain_git(fleet.hub, "grep", "From c", "main", check=False)


def test_join_never_creates_the_repository_and_leaves_nothing_behind(fleet, monkeypatch):
    two_in_a_set(fleet)
    result = join_cli(fleet, monkeypatch, "c", "x", hub=fleet.tmp / "not-there.git")
    assert result.exit_code == 2 and "never creates" in result.output
    assert not (fleet.tmp / "not-there.git").exists() and repo_of(fleet, "c") is None


def test_join_needs_a_terminal_and_refuses_an_address_with_credentials(fleet, monkeypatch):
    two_in_a_set(fleet)
    assert join_cli(fleet, monkeypatch, "c", "x", tty=False).exit_code == 2
    fleet.use("c")
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    bad = CliRunner().invoke(cli, ["sync", "join", "--remote", "https://user:pw@example.com/kb.git"], input="x\n")
    assert bad.exit_code == 2 and "pw" not in bad.output and repo_of(fleet, "c") is None


def test_join_copies_the_notes_first(fleet, monkeypatch):
    two_in_a_set(fleet)
    aid, afp = machine(fleet, "a")
    done = join_cli(fleet, monkeypatch, "c", afp)
    (line,) = [ln for ln in done.output.splitlines() if ln.startswith("a copy of the notes")]
    import tarfile

    with tarfile.open(line.split(": ", 1)[1].strip()) as tar:
        assert "documents/mine.md" in tar.getnames()


def test_join_to_a_hub_with_no_main_makes_this_machine_the_first(fleet, monkeypatch):
    fleet.make("c")
    plain_git(fleet.tmp, "init", "-q", "--bare", "--initial-branch=main", str(fleet.hub))
    done = join_cli(fleet, monkeypatch, "c", "unused")
    assert done.exit_code == 0 and "no main" in done.output
    assert plain_git(fleet.hub, "rev-parse", "main").strip()


def test_join_refuses_a_machine_that_already_has_an_outbox(fleet, monkeypatch):
    make(fleet, "a")
    plain_git(fleet.tmp, "init", "-q", "--bare", "--initial-branch=main", str(fleet.hub))
    assert "already has an outbox" in join_cli(fleet, monkeypatch, "a", "x").output


# ---------------------------------------------------------------- leave


def leave_cli(fleet, name, *args):
    fleet.use(name)
    return CliRunner().invoke(cli, ["sync", "leave", "--hub", str(fleet.hub), "--yes", *args])


def refs(hub) -> list[str]:
    return plain_git(hub, "for-each-ref", "--format=%(refname)").split()


def test_leave_retires_the_machine_tags_it_and_removes_its_branch_but_the_notes_stay(fleet):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    aid, _afp = machine(fleet, "a")
    assert f"refs/heads/host/{aid}" in refs(fleet.hub)
    done = leave_cli(fleet, "a")
    assert done.exit_code == 0, done.output
    assert f"refs/heads/host/{aid}" not in refs(fleet.hub) and f"refs/tags/retired/host/{aid}" in refs(fleet.hub)
    assert "From a" in plain_git(fleet.hub, "grep", "From a", "main")                 # what is on main stays
    assert fleet.now("b").exit_code == 0
    rows = outbox_hosts.host_rows(repo_of(fleet, "b"))
    assert [r["retired"] for r in rows if r["id"] == aid] == [True]


def test_a_machine_that_left_does_not_sync_until_it_has_a_new_key(fleet, monkeypatch):
    make(fleet, "a", "b")
    assert fleet.now("a").exit_code == 0
    assert leave_cli(fleet, "a").exit_code == 0
    again = fleet.now("a")
    assert again.exit_code == 2 and "left the set" in again.output
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("a")
    assert CliRunner().invoke(cli, ["sync", "rekey"]).exit_code == 0
    assert "left the set" not in fleet.now("a").output


def test_a_retired_host_file_is_not_made_active_again(fleet):
    make(fleet, "a")
    assert fleet.now("a").exit_code == 0
    assert leave_cli(fleet, "a").exit_code == 0
    repo = repo_of(fleet, "a")
    assert outbox_hosts.stage_host_file(repo) is None


def test_only_the_own_branch_may_be_deleted_on_a_hub(fleet):
    make(fleet, "a")
    assert fleet.now("a").exit_code == 0
    repo = repo_of(fleet, "a")
    with pytest.raises(outbox.OutboxError):
        outbox_sync._transfer(repo, "push", fleet.hub, ":refs/heads/main")
    assert "refs/heads/main" in refs(fleet.hub)


# ---------------------------------------------------------------- #104


def test_a_key_this_machine_revoked_before_a_new_key_needs_a_second_confirmation(fleet, monkeypatch):
    make(fleet, "a", "b", "c")
    for n in "acb":
        fleet.add(n, f"From {n}")
        assert fleet.now(n).exit_code == 0
    assert fleet.now("a").exit_code == 0                                    # a has taken what c wrote, before it revokes c
    cid, cfp = machine(fleet, "c")
    bid, bfp = machine(fleet, "b")
    fleet.use("a")
    assert CliRunner().invoke(cli, ["sync", "revoke", cid, "--anyway"]).exit_code == 0
    assert fleet.now("a").exit_code == 0                                    # a's revoke is in its history
    (fleet.state("a") / "sync" / "trust.json").unlink()                     # the trust list is lost
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    assert CliRunner().invoke(cli, ["sync", "rekey"]).exit_code == 0
    assert trust_list(fleet, "a")["advisory"] == {cfp: cid} and trust_list(fleet, "a")["confirmed"] == {}
    branch = f"refs/heads/host/{bid}"                                       # b took a commit that c signed
    tree = plain_git(fleet.hub, "rev-parse", f"{branch}^{{tree}}").strip()
    taken = plain_git(fleet.hub, *signing(fleet, "c"), "commit-tree", "-S", tree, "-p", branch, "-m", "from c").strip()
    plain_git(fleet.hub, "update-ref", branch, taken)
    assert fleet.now("a").exit_code == 1
    first = trust(fleet, monkeypatch, "a", "b")                            # only the fingerprint typed: not enough
    assert first.exit_code != 0 and "revoked" in first.output and trust_list(fleet, "a")["confirmed"] == {}
    fleet.use("a")
    second = CliRunner().invoke(cli, ["sync", "trust", bid], input=bfp + "\n" + cid + "\n")
    assert second.exit_code == 0 and set(trust_list(fleet, "a")["confirmed"]) == {bfp}


def test_a_machine_with_no_advice_is_pinned_with_one_confirmation(fleet, monkeypatch):
    make(fleet, "a", "b", trusted=False)
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 1
    assert trust(fleet, monkeypatch, "b", "a").exit_code == 0


# ---------------------------------------------------------------- the review of #109

KEY = "AKIA" + "Q3EGR7TZXW5LMNPB"


def test_a_commit_that_arrives_during_leave_is_judged_too(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    repo, rel = repo_of(fleet, "a"), md(fleet, "a")[0]
    real, calls = outbox_sync.sync_now, []

    def then_a_write(*a, **k):
        done = real(*a, **k)
        calls.append(1)
        if len(calls) == 2:                                                # another process commits before leave goes on
            p = repo / rel
            p.write_text(p.read_text() + f"\naws_access_key_id = {KEY}\n")
            plain_git(repo, "add", "--", rel)
            plain_git(repo, "commit", "-q", "-m", "write")
        return done

    monkeypatch.setattr(outbox_sync, "sync_now", then_a_write)
    leave_cli(fleet, "a")
    assert KEY not in plain_git(fleet.hub, "log", "-p", "--all", "--no-color")


def test_leave_can_be_finished_after_it_stopped_between_tag_and_branch(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    aid, _ = machine(fleet, "a")
    real = outbox_sync._transfer

    def no_delete(repo, op, hub, *r):
        if op == "push" and r[0].startswith(":"):
            raise outbox.OutboxError("network gone")
        return real(repo, op, hub, *r)

    monkeypatch.setattr(outbox_sync, "_transfer", no_delete)
    assert leave_cli(fleet, "a").exit_code == 2
    monkeypatch.setattr(outbox_sync, "_transfer", real)
    done = leave_cli(fleet, "a")
    assert done.exit_code == 0 and f"refs/heads/host/{aid}" not in refs(fleet.hub) and f"refs/tags/retired/host/{aid}" in refs(fleet.hub)
    assert leave_cli(fleet, "a").exit_code == 0                              # and a third run has nothing left to do


def test_a_tag_of_that_name_that_is_not_this_machines_stops_leave(fleet):
    make(fleet, "a", "b")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    aid, _ = machine(fleet, "a")
    tree = plain_git(fleet.hub, "rev-parse", "main^{tree}").strip()
    other = plain_git(fleet.hub, "commit-tree", tree, "-m", "not signed by a").strip()
    plain_git(fleet.hub, "update-ref", f"refs/tags/retired/host/{aid}", other)
    done = leave_cli(fleet, "a")
    assert done.exit_code == 2 and "not this machine's" in done.output and f"refs/heads/host/{aid}" in refs(fleet.hub)


def test_a_join_run_again_after_pinning_does_not_claim_to_be_the_first_machine(fleet, monkeypatch):
    two_in_a_set(fleet)
    aid, afp = machine(fleet, "a")
    real, calls = outbox_sync.sync_now, []

    def second_fails(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise outbox.OutboxError("network gone")
        return real(*a, **k)

    monkeypatch.setattr(outbox_sync, "sync_now", second_fails)
    assert join_cli(fleet, monkeypatch, "c", afp).exit_code == 2
    monkeypatch.setattr(outbox_sync, "sync_now", real)
    again = join_cli(fleet, monkeypatch, "c", afp)
    assert again.exit_code == 0 and "is the first machine" not in again.output and f"trusted machine {aid}" in again.output


def test_join_says_the_copy_of_the_notes_stays_and_hosts_says_a_retired_key_is_still_trusted(fleet, monkeypatch):
    two_in_a_set(fleet)
    aid, afp = machine(fleet, "a")
    assert "copy stays on this machine until you remove it" in join_cli(fleet, monkeypatch, "c", afp).output
    assert leave_cli(fleet, "a").exit_code == 0
    assert fleet.now("b").exit_code == 0
    fleet.use("b")
    shown = CliRunner().invoke(cli, ["sync", "hosts"]).output
    assert [ln for ln in shown.splitlines() if ln.startswith(aid)][0].endswith("its key stays trusted until you revoke it)")


def leave_direct(fleet, name):
    fleet.use(name)
    return outbox_sync.leave_machine(fleet.kb(name), str(fleet.hub))


def test_leave_stopped_after_the_tag_runs_again(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "A1")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    real = outbox_sync._transfer

    def crash(repo, op, hub, *specs):
        if op == "push" and specs and specs[0].startswith(":"):
            raise KeyboardInterrupt
        return real(repo, op, hub, *specs)

    monkeypatch.setattr(outbox_sync, "_transfer", crash)
    with pytest.raises(KeyboardInterrupt):
        leave_direct(fleet, "b")
    monkeypatch.setattr(outbox_sync, "_transfer", real)
    bid, _ = machine(fleet, "b")
    leave_direct(fleet, "b")
    names = refs(fleet.hub)
    assert f"refs/heads/host/{bid}" not in names and f"refs/tags/retired/host/{bid}" in names


def test_the_leave_tag_pushes_only_judged_content(fleet, monkeypatch):
    make(fleet, "a", "b")
    fleet.add("a", "A1")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"
    real, n = outbox_sync.sync_now, {"c": 0}

    def then_a_write(*a, **k):
        done = real(*a, **k)
        n["c"] += 1
        if n["c"] == 2:
            repo = outbox.outbox_repo()
            rel = [p for p in plain_git(repo, "ls-files").split() if p.endswith(".md")][0]
            (repo / rel).write_text((repo / rel).read_text() + f"\ntoken {secret}\n")
            plain_git(repo, "commit", "-q", "-am", "write")
        return done

    monkeypatch.setattr(outbox_sync, "sync_now", then_a_write)
    leave_direct(fleet, "b")
    bid, _ = machine(fleet, "b")
    assert plain_git(fleet.hub, "grep", "-l", secret, f"refs/tags/retired/host/{bid}", check=False) == ""
    assert secret not in plain_git(fleet.hub, "log", "-p", "--all", "--no-color")


def test_a_join_stopped_right_after_init_runs_again(fleet, monkeypatch):
    two_in_a_set(fleet)
    real = outbox.init_local

    def crash(*a, **k):
        real(*a, **k)
        raise KeyboardInterrupt

    monkeypatch.setattr(outbox, "init_local", crash)
    _aid, afp = machine(fleet, "a")
    join_cli(fleet, monkeypatch, "c", afp)
    monkeypatch.setattr(outbox, "init_local", real)
    assert join_cli(fleet, monkeypatch, "c", afp).exit_code == 0


def test_leave_run_again_after_a_stop_does_not_commit_a_second_time(fleet, monkeypatch):
    make(fleet, "a", "b")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    real, n = outbox_sync.sync_now, {"c": 0}

    def second_fails(*a, **k):
        n["c"] += 1
        if n["c"] == 2:
            raise outbox.OutboxError("network gone")
        return real(*a, **k)

    monkeypatch.setattr(outbox_sync, "sync_now", second_fails)
    assert leave_cli(fleet, "b").exit_code == 2
    monkeypatch.setattr(outbox_sync, "sync_now", real)
    assert leave_cli(fleet, "b").exit_code == 0
    assert plain_git(repo_of(fleet, "b"), "log", "--format=%s", "--all").split("\n").count("sync: leave") == 1


# ---------------------------------------------------------------- a network remote: the key first, and errors that say why

REMOTE = "ssh://git@example.com/me/kb.git"


def join_remote(fleet, monkeypatch, name, typed="x"):
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use(name)
    return CliRunner().invoke(cli, ["sync", "join", "--remote", REMOTE, "--no-reindex"], input=typed + "\n")


def answering(monkeypatch, code: int, stderr: str) -> list:
    import subprocess

    calls: list = []

    def fake(repo, op, hub, *refspecs):
        calls.append(op)
        return subprocess.CompletedProcess([op], code, "", stderr)

    monkeypatch.setattr(outbox_sync, "_transfer", fake)
    return calls


def test_the_first_join_to_a_network_remote_shows_the_key_and_fetches_nothing(fleet, monkeypatch):
    two_in_a_set(fleet)
    calls = answering(monkeypatch, 0, "")
    done = join_remote(fleet, monkeypatch, "c")
    assert done.exit_code == 0, done.output
    assert calls == []                                                      # nothing reached the remote
    fleet.use("c")
    pub = (outbox.signing_key().parent / "key.pub").read_text().strip()
    assert pub in done.output and "deploy key with write access" in done.output
    assert outbox_trust.own_fingerprint() in done.output
    assert "example.com" not in done.output                                 # the address is never shown


@pytest.mark.parametrize(("stderr", "says"), [
    ("git@example.com: Permission denied (publickey).\nfatal: Could not read from remote repository.\n", "deploy key with write access"),
    ("ERROR: Repository not found.\nfatal: Could not read from remote repository.\n", "check the address"),
    ("No ED25519 host key is known for example.com and you have requested strict checking.\nHost key verification failed.\n", "host key"),
])
def test_a_join_run_again_says_why_the_remote_did_not_answer(fleet, monkeypatch, stderr, says):
    two_in_a_set(fleet)
    answering(monkeypatch, 0, "")
    assert join_remote(fleet, monkeypatch, "c").exit_code == 0
    calls = answering(monkeypatch, 128, stderr)
    done = join_remote(fleet, monkeypatch, "c")
    assert done.exit_code == 2 and calls == ["ls-remote"]
    assert says in done.output and "did not answer" not in done.output
    assert "example.com" not in done.output


def test_a_hub_that_does_not_answer_for_another_reason_says_so_as_before():
    import subprocess

    assert outbox_sync.no_answer(subprocess.CompletedProcess([], 128, "", "fatal: unable to access: timed out")) == \
        "the hub did not answer: nothing was changed"


def test_a_join_to_a_local_hub_does_not_stop_for_a_key(fleet, monkeypatch):
    two_in_a_set(fleet)
    _aid, afp = machine(fleet, "a")
    done = join_cli(fleet, monkeypatch, "c", afp)
    assert done.exit_code == 0 and "deploy key with write access" not in done.output and "trusted machine" in done.output


def test_a_first_join_to_an_https_remote_does_not_stop_for_a_key_and_says_ssh_is_needed(fleet, monkeypatch):
    two_in_a_set(fleet)
    calls = answering(monkeypatch, 128, "fatal: could not read Username for 'https://example.com': terminal prompts disabled\n")
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("c")
    done = CliRunner().invoke(cli, ["sync", "join", "--remote", "https://example.com/me/kb.git", "--no-reindex"], input="x\n")
    assert done.exit_code == 2 and calls == ["ls-remote"]
    assert "ssh address" in done.output and "deploy key with write access" not in done.output
    assert "example.com" not in done.output


def test_an_https_repository_error_is_not_answered_with_deploy_key_advice():
    import subprocess

    from reflect_kb import outbox_remote

    done = subprocess.CompletedProcess([], 128, "", "remote: Repository not found.\nfatal: repository not found\n")
    https = outbox_remote.parse_remote("https://example.com/me/kb.git")
    ssh = outbox_remote.parse_remote("ssh://git@example.com/me/kb.git")
    assert "ssh address" in outbox_sync.no_answer(done, https) and "deploy key with write access" not in outbox_sync.no_answer(done, https)
    assert "check the address" in outbox_sync.no_answer(done, ssh)
    assert "check it" in outbox_sync.no_answer(done, https)                        # a wrong address is named for both kinds


def test_a_network_transfer_reads_untranslated_git_errors():
    from reflect_kb import outbox_remote

    for spec in ("ssh://git@example.com/me/kb.git", "https://example.com/me/kb.git"):
        _extra, env = outbox_remote.transport(outbox_remote.parse_remote(spec), Path("/k"))
        assert env["LC_ALL"] == "C" and env["LANGUAGE"] == ""


def test_a_join_begun_over_https_and_run_again_over_ssh_still_shows_the_key_first(fleet, monkeypatch):
    two_in_a_set(fleet)
    answering(monkeypatch, 128, "fatal: could not read Username for 'https://example.com': terminal prompts disabled\n")
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("c")
    assert CliRunner().invoke(cli, ["sync", "join", "--remote", "https://example.com/me/kb.git", "--no-reindex"], input="x\n").exit_code == 2
    calls = answering(monkeypatch, 0, "")
    done = join_remote(fleet, monkeypatch, "c")
    assert done.exit_code == 0 and calls == [] and "deploy key with write access" in done.output
