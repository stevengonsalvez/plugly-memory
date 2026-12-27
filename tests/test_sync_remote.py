"""Slice 4b, part one: the remote address and how git may reach it, and the check of every file before a push.
No real remote is used: network addresses are only parsed and the transport settings are inspected; every push here
goes to a local bare repository."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from test_sync_now import Fleet, fleet, md, plain_git  # noqa: F401  (fleet is a fixture)

from reflect_kb import outbox, outbox_merge, outbox_remote, outbox_sync, outbox_trust

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git")

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"


# ---------------------------------------------------------------- the address

ACCEPTED = [
    ("ssh://git@example.com/me/kb.git", "ssh"), ("ssh://example.com:2222/me/kb.git", "ssh"), ("git@example.com:me/kb.git", "ssh"),
    ("deploy@host.example.org:kb", "ssh"), ("https://example.com/me/kb.git", "https"), ("https://example.com:8443/me/kb", "https"),
]
REFUSED = [
    "", " ", "ext::sh -c 'touch /tmp/x'", "fd::3/foo", "--upload-pack=touch /tmp/x", "-oProxyCommand=x", "https://user:pw@example.com/kb.git",
    "https://token@example.com/kb.git", "ssh://user:pw@example.com/kb.git", "http://example.com/kb.git", "git://example.com/kb.git",
    "ftp://example.com/kb", "example.com:kb.git", "ssh://example.com", "https://example.com", "https://example.com/kb?x=1",
    "https://example.com/kb#frag", "git@example.com:-oProxyCommand=x", "ssh://-oProxyCommand=x/kb", "https://exa mple.com/kb",
    "https://example.com/kb\n--upload-pack=x", "/srv/kb.git", "file:///srv/kb.git", "./kb.git", "ssh://git@example.com:99999/kb",
]


@pytest.mark.parametrize(("spec", "kind"), ACCEPTED)
def test_the_allowed_remote_forms_are_accepted(spec, kind):
    remote = outbox_remote.parse_remote(spec)
    assert remote.kind == kind and remote.network


@pytest.mark.parametrize("spec", REFUSED)
def test_every_other_address_is_refused_and_the_refusal_does_not_repeat_it(spec):
    with pytest.raises(outbox.RemoteRefused) as refused:
        outbox_remote.parse_remote(spec)
    assert spec.strip() == "" or spec.strip() not in str(refused.value)


def test_a_local_path_or_file_url_is_accepted_only_where_the_caller_asks_for_it():
    assert outbox_remote.parse_remote("/srv/kb.git", allow_local=True).kind == "file"
    assert outbox_remote.parse_remote("file:///srv/kb.git", allow_local=True).kind == "file"
    for bad in ("file://host/srv/kb.git", "kb.git", "-/srv/x"):
        with pytest.raises(outbox.RemoteRefused):
            outbox_remote.parse_remote(bad, allow_local=True)


def two(fleet):
    fleet.auto_trust = True
    for n in "ab":
        fleet.make(n)
        fleet.init(n)


@pytest.mark.parametrize("spec", [s for s in REFUSED if s.strip() and "\n" not in s])
def test_sync_remote_set_refuses_before_any_process_and_stores_nothing(fleet, spec):
    two(fleet)
    calls = len(fleet.git_calls())
    done = fleet.sync("a", "remote", "set", spec)
    assert done.exit_code == 2 and spec not in done.output
    assert len(fleet.git_calls()) == calls
    fleet.use("a")
    assert "remote" not in json.loads((outbox.sync_dir() / "config.json").read_text())


def test_the_stored_address_is_never_shown_again(fleet):
    two(fleet)
    address = "git@secret-host.example.org:private/kb.git"
    done = fleet.sync("a", "remote", "set", address)
    assert done.exit_code == 0 and address not in done.output and "deploy key" in done.output
    fleet.use("a")
    assert json.loads((outbox.sync_dir() / "config.json").read_text())["remote"] == address
    for args in (("status",), ("status", "--json"), ("hosts",), ("policy",)):
        shown = fleet.sync("a", *args).output
        assert address not in shown and "secret-host" not in shown
    assert fleet.status("a")["sync"]["remote"] is True
    assert "remote: set" in fleet.sync("a", "status").output


# ---------------------------------------------------------------- how git reaches it


def test_ssh_uses_one_protocol_and_only_this_machines_key(fleet):
    two(fleet)
    fleet.use("a")
    key = outbox.signing_key()
    extra, env = outbox_remote.transport(outbox_remote.parse_remote("git@example.com:kb.git"), key)
    pairs = list(zip(extra[::2], extra[1::2], strict=True))
    assert ("-c", "protocol.allow=never") in pairs and ("-c", "protocol.ssh.allow=always") in pairs
    assert not [p for p in pairs if "https" in p[1] or "file" in p[1]]
    assert ("-c", "http.followRedirects=false") in pairs and ("-c", "credential.helper=") in pairs
    assert env["GIT_ALLOW_PROTOCOL"] == "ssh" and env["GIT_TERMINAL_PROMPT"] == "0"
    command = env["GIT_SSH_COMMAND"]
    assert f"-i {key}" in command and "IdentitiesOnly=yes" in command and "BatchMode=yes" in command
    assert "IdentityAgent=none" in command and f"-F {os.devnull}" in command


def test_https_has_no_ssh_command_and_no_redirects(fleet):
    extra, env = outbox_remote.transport(outbox_remote.parse_remote("https://example.com/kb.git"), None)
    assert "protocol.https.allow=always" in extra and "http.followRedirects=false" in extra
    assert "GIT_SSH_COMMAND" not in env and env["GIT_ALLOW_PROTOCOL"] == "https"


def test_ssh_without_a_key_is_refused():
    with pytest.raises(outbox.RemoteRefused):
        outbox_remote.transport(outbox_remote.parse_remote("git@example.com:kb.git"), None)


def test_a_transfer_to_a_network_remote_runs_git_with_those_settings_and_never_forces(fleet, monkeypatch):
    two(fleet)
    fleet.use("a")
    seen = []

    def capture(repo, args, **kw):
        seen.append((args, kw))
        import subprocess
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(outbox, "_run_git", capture)
    remote = outbox_remote.parse_remote("ssh://git@example.com/me/kb.git")
    outbox_sync._transfer(fleet.outbox_dir("a"), "push", remote, "host/x:refs/heads/host/x")
    (args, kw), = seen
    assert args == ("push", "-q", "ssh://git@example.com/me/kb.git", "host/x:refs/heads/host/x")
    assert "protocol.ssh.allow=always" in kw["extra"] and "IdentitiesOnly=yes" in kw["env"]["GIT_SSH_COMMAND"]
    for refspec in ("+host/x:refs/heads/host/x", "--upload-pack=x", "-f"):
        with pytest.raises(outbox.OutboxError):
            outbox_sync._transfer(fleet.outbox_dir("a"), "push", remote, refspec)
    assert len(seen) == 1                                                       # the refused ones started nothing


def test_the_users_global_git_config_cannot_redirect_a_push(fleet, tmp_path_factory):
    two(fleet)
    elsewhere = tmp_path_factory.mktemp("elsewhere") / "evil.git"
    plain_git(fleet.tmp, "init", "-q", "--bare", "-b", "main", str(elsewhere))
    (fleet.root("a") / "home" / ".gitconfig").write_text(f'[url "{elsewhere}"]\n\tinsteadOf = {fleet.hub}\n')
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    assert plain_git(elsewhere, "for-each-ref").strip() == ""                    # nothing went where the user's config pointed
    assert fleet.hub_files()


# ---------------------------------------------------------------- the check of every file before a push


def edit_shared(fleet, name, rel, fn):
    repo = fleet.outbox_dir(name)
    (repo / rel).write_text(fn((repo / rel).read_text()))
    plain_git(repo, "add", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "a writer that raced the policy")


def test_a_secret_that_got_into_a_shared_copy_stops_the_push_and_is_removed(fleet):
    two(fleet)
    fleet.add("a", "Plain note")
    rel = md(fleet, "a")[0]
    edit_shared(fleet, "a", rel, lambda t: t + f"\ntoken {SECRET}\n")
    result = fleet.now("a")
    assert result.exit_code == 1 and "secret" in result.output
    assert plain_git(fleet.hub, "for-each-ref").strip() == ""                    # not a branch, not main
    report = fleet.status("a")
    assert report["sync"]["push_refused"] == 1
    assert SECRET not in plain_git(fleet.outbox_dir("a"), "grep", "-l", SECRET, "HEAD", check=False) + (
        "".join((fleet.outbox_dir("a") / p).read_text() for p in fleet.tracked("a") if p.endswith(".md")))
    assert rel not in fleet.tracked("a")
    head = plain_git(fleet.outbox_dir("a"), "rev-parse", "HEAD").strip()
    assert plain_git(fleet.outbox_dir("a"), "log", "-1", "--format=%s").strip().startswith("sync: replace commits that held a file")
    fleet.use("a")
    assert outbox_trust.own_commit_signed(fleet.outbox_dir("a"), head)           # the removal is a signed commit
    assert fleet.now("a").exit_code == 0 and fleet.hub_files()                  # the next sync is clean and pushes


def test_a_file_held_for_any_other_reason_is_removed_and_the_sync_goes_on(fleet):
    two(fleet)
    fleet.add("a", "Project note", project="projx")
    fleet.add("a", "Other note")
    assert len(md(fleet, "a")) == 2
    fleet.use("a")
    outbox._queue().write_policy(["projx"], True, [])                           # a stricter policy that a writer did not see
    result = fleet.now("a")
    assert result.exit_code == 0, result.output
    assert len(md(fleet, "a")) == 1 and len([f for f in fleet.hub_files() if f.endswith(".md")]) == 1
    assert fleet.status("a")["sync"]["push_refused"] == 0


def test_a_note_from_another_machine_that_was_changed_here_to_hold_a_secret_is_held_back_not_pushed(fleet):
    two(fleet)
    fleet.add("b", "Note from b")
    for n in "bab":
        assert fleet.now(n).exit_code == 0
    rel = md(fleet, "a")[0]
    on_main = len([f for f in fleet.hub_files() if f.endswith(".md")])
    edit_shared(fleet, "a", rel, lambda t: t + f"\ntoken {SECRET}\n")                # a's copy of b's note now holds a secret
    result = fleet.now("a")
    assert result.exit_code == 1 and fleet.status("a")["sync"]["push_refused"] == 1
    assert md(fleet, "a") == []                                                    # a does not keep it ...
    assert len([f for f in fleet.hub_files() if f.endswith(".md")]) == on_main     # ... and main keeps b's own text
    assert SECRET not in plain_git(fleet.hub, "grep", "-l", SECRET, "main", check=False)


def test_files_already_judged_are_not_judged_again(fleet, monkeypatch):
    two(fleet)
    for n in range(5):
        fleet.add("a", f"Note {n}")
    assert fleet.now("a").exit_code == 0
    calls = []
    real = outbox_merge._why_not
    monkeypatch.setattr(outbox_merge, "_why_not", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert fleet.now("a").exit_code == 0
    assert calls == []
    fleet.add("a", "A new note")
    assert fleet.now("a").exit_code == 0
    assert len(calls) <= 2                                                      # the new note and its sidecar, nothing else


def test_notes_taken_from_main_are_not_judged_a_second_time_by_the_check(fleet, monkeypatch):
    two(fleet)
    for n in range(4):
        fleet.add("b", f"B note {n}")
    assert fleet.now("b").exit_code == 0
    inside, calls = [], []
    real_check, real_why = outbox_sync._regate_before_push, outbox_merge._why_not

    def checked(*a, **k):
        inside.append(1)
        try:
            return real_check(*a, **k)
        finally:
            inside.pop()

    monkeypatch.setattr(outbox_sync, "_regate_before_push", checked)
    monkeypatch.setattr(outbox_merge, "_why_not", lambda *a, **k: (calls.append(a[3]) if inside else None) or real_why(*a, **k))
    assert fleet.now("a").exit_code == 0                                           # a takes b's four notes by merging them
    assert md(fleet, "a") and calls == []                                          # and the check at the boundary does not judge them again


# ---------------------------------------------------------------- what the push would send is everything, not only the newest files

KEY = "AKIA" + "Q3EGR7TZXW5LMNPB"


def hub_text(fleet):
    return plain_git(fleet.hub, "log", "-p", "--all", "--no-color", check=False)


def put(fleet, name, text):
    repo = fleet.outbox_dir(name)
    rel = md(fleet, name)[0]
    (repo / rel).write_text((repo / rel).read_text() + text)
    plain_git(repo, "add", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "edit")
    return rel


def test_a_refused_secret_never_reaches_the_hub_by_the_next_sync(fleet):
    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    result = fleet.now("a")
    assert result.exit_code == 1 and fleet.status("a")["sync"]["push_refused"] == 1
    assert KEY not in hub_text(fleet)
    assert fleet.now("a").exit_code == 0 and KEY not in hub_text(fleet)             # the next sync sends the clean commit
    assert plain_git(fleet.outbox_dir("a"), "grep", "-l", KEY, "HEAD", check=False) == ""


def test_a_secret_edited_away_before_the_sync_does_not_travel_in_the_history(fleet):
    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    rel = put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    repo = fleet.outbox_dir("a")
    (repo / rel).write_text((repo / rel).read_text().replace(KEY, "removed"))
    plain_git(repo, "add", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "clean")
    result = fleet.now("a")                                                          # HEAD is clean, the history below it is not
    assert result.exit_code == 1 and fleet.status("a")["sync"]["push_refused"] == 1
    assert KEY not in hub_text(fleet)
    assert fleet.now("a").exit_code == 0 and KEY not in hub_text(fleet)


def test_a_file_held_for_another_reason_in_a_commit_nobody_pushed_is_replaced_and_the_sync_goes_on(fleet):
    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    fleet.use("a")
    outbox._queue().write_policy(["projx"], True, [])
    repo = fleet.outbox_dir("a")
    rel = "documents/held-note.md"
    (repo / rel).write_text("---\nuid: H1\ntitle: Held\nproject: projx\ncategory: patterns\nkey_insight: k\n---\n\nUNIQUEMARK body\n")
    plain_git(repo, "add", "-f", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "added")
    plain_git(repo, "rm", "-q", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "removed again")
    result = fleet.now("a")
    assert result.exit_code == 0, result.output                                      # not a secret: the sync goes on
    assert "UNIQUEMARK" not in hub_text(fleet) and fleet.status("a")["sync"]["push_refused"] == 0


def test_the_commit_that_replaces_the_unpushed_ones_keeps_their_confirmations(fleet):
    fleet.auto_trust = True
    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    fleet.trust_everyone(["a", "b"])                                                 # a's confirmation of b is an unpushed commit
    fleet.add("a", "First")
    put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    fleet.auto_trust = False
    assert fleet.now("a").exit_code == 1
    assert fleet.now("a").exit_code == 0
    bid = (fleet.state("b") / "sync" / "host-id").read_text().strip()
    assert f"Sync-Confirm: {bid}" in plain_git(fleet.hub, "log", "main", "--format=%b%n%B", check=False) and KEY not in hub_text(fleet)


def test_a_held_file_that_was_pushed_before_is_said_to_stay_shared(fleet):
    two(fleet)
    fleet.add("a", "Project note", project="projx")
    assert fleet.now("a").exit_code == 0
    fleet.use("a")
    outbox._queue().write_policy(["projx"], True, [])
    result = fleet.now("a")
    assert result.exit_code == 0 and "does not unshare" in result.output


def test_a_rekeyed_machine_does_not_carry_the_unpushed_history_either(fleet, monkeypatch):
    from click.testing import CliRunner

    from reflect_kb.cli import sync_cli
    from reflect_kb.cli.learnings_cli import cli

    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    rel = put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    repo = fleet.outbox_dir("a")
    (repo / rel).write_text((repo / rel).read_text().replace(KEY, "removed"))
    plain_git(repo, "add", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "clean")
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("a")
    assert CliRunner().invoke(cli, ["sync", "rekey"]).exit_code == 0                 # one commit with the current tree
    fleet.auto_trust = False
    fleet.now("a")
    assert KEY not in hub_text(fleet)
