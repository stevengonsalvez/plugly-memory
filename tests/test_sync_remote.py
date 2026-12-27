"""Slice 4b, part one: the remote address and how git may reach it, and the check of every file before a push.
No real remote is used: network addresses are only parsed and the transport settings are inspected; every push here
goes to a local bare repository."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_sync_now import Fleet, fleet, md, plain_git  # noqa: F401  (fleet is a fixture)
from test_sync_trust import make, tree_with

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
    "https://example.com/kb\n--upload-pack=x", "git@example.com:kb.git?x=1", "git@example.com:kb.git#frag", "/srv/kb.git", "file:///srv/kb.git", "./kb.git", "ssh://git@example.com:99999/kb",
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
    head = plain_git(fleet.outbox_dir("a"), "rev-parse", "HEAD").strip()
    outbox_sync._APPROVED.add(head)                                              # as _send does after judging this exact commit
    outbox_sync._transfer(fleet.outbox_dir("a"), "push", remote, f"{head}:refs/heads/host/x")
    (args, kw), = [c for c in seen if c[0][0] == "push"]
    assert args == ("push", "-q", "ssh://git@example.com/me/kb.git", f"{head}:refs/heads/host/x")
    assert "protocol.ssh.allow=always" in kw["extra"] and "IdentitiesOnly=yes" in kw["env"]["GIT_SSH_COMMAND"]
    for refspec in (f"+{head}:refs/heads/host/x", "--upload-pack=x", "-f", f"{'0' * 40}:refs/heads/host/x"):
        with pytest.raises(outbox.OutboxError):
            outbox_sync._transfer(fleet.outbox_dir("a"), "push", remote, refspec)
    assert len([c for c in seen if c[0][0] == "push"]) == 1                     # the refused ones started nothing


def test_the_users_global_git_config_cannot_redirect_a_push(fleet, tmp_path_factory):
    two(fleet)
    elsewhere = tmp_path_factory.mktemp("elsewhere") / "evil.git"
    plain_git(fleet.tmp, "init", "-q", "--bare", "-b", "main", str(elsewhere))
    (fleet.root("a") / "home" / ".gitconfig").write_text(f'[url "{elsewhere}"]\n\tinsteadOf = {fleet.hub}\n')
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    assert plain_git(elsewhere, "for-each-ref").strip() == ""                    # nothing went where the user's config pointed
    assert fleet.hub_files()


# ---------------------------------------------------------------- one function sends, and it judges exactly what the hub does not have yet

KEY = "AKIA" + "Q3EGR7TZXW5LMNPB"


def hub_text(fleet):
    return plain_git(fleet.hub, "log", "-p", "--all", "--no-color", check=False)


def edit_shared(fleet, name, rel, fn):
    repo = fleet.outbox_dir(name)
    (repo / rel).write_text(fn((repo / rel).read_text()))
    plain_git(repo, "add", "--", rel)
    plain_git(repo, "commit", "-q", "-m", "a writer that raced the policy")


def put(fleet, name, text):
    rel = md(fleet, name)[0]
    edit_shared(fleet, name, rel, lambda t: t + text)
    return rel


def test_a_secret_that_got_into_a_shared_copy_stops_the_push_and_is_replaced(fleet):
    two(fleet)
    fleet.add("a", "Plain note")
    rel = md(fleet, "a")[0]
    edit_shared(fleet, "a", rel, lambda t: t + f"\ntoken {SECRET}\n")
    result = fleet.now("a")
    assert result.exit_code == 1 and "secret" in result.output
    assert plain_git(fleet.hub, "for-each-ref").strip() == ""                    # not a branch, not main
    assert fleet.status("a")["sync"]["push_refused"] == 1
    repo = fleet.outbox_dir("a")
    assert plain_git(repo, "grep", "-l", SECRET, "HEAD", check=False) == "" and rel not in fleet.tracked("a")
    assert plain_git(repo, "log", "-1", "--format=%s").strip().startswith("sync: replace commits that held a file")
    fleet.use("a")
    assert outbox_trust.own_commit_signed(repo, plain_git(repo, "rev-parse", "HEAD").strip())   # the replacement is signed
    assert fleet.now("a").exit_code == 0 and fleet.hub_files()                  # the next sync is clean and pushes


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
    assert "First" in "".join(plain_git(fleet.hub, "show", f"main:{p}") for p in fleet.hub_files() if p.endswith(".md"))   # the older text stays


def test_a_secret_edited_away_before_the_sync_does_not_travel_in_the_history(fleet):
    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    rel = put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    edit_shared(fleet, "a", rel, lambda t: t.replace(KEY, "removed"))
    result = fleet.now("a")                                                          # HEAD is clean, the history below it is not
    assert result.exit_code == 1 and fleet.status("a")["sync"]["push_refused"] == 1
    assert KEY not in hub_text(fleet)
    assert fleet.now("a").exit_code == 0 and KEY not in hub_text(fleet)


def test_a_cleaned_working_copy_does_not_hide_a_committed_secret(fleet):
    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    rel = put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    path = fleet.outbox_dir("a") / rel
    path.write_text(path.read_text().replace(KEY, "cleaned in the working copy only"))      # not committed
    assert fleet.now("a").exit_code == 1 and KEY not in hub_text(fleet)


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


def test_a_file_that_may_not_be_shared_at_all_is_refused_like_any_other(fleet):
    two(fleet)
    fleet.add("a", "First")
    repo = fleet.outbox_dir("a")
    (repo / "documents" / "odd.bin").write_bytes(b"not a note")
    (repo / "elsewhere").mkdir()
    (repo / "elsewhere" / "file.txt").write_text("not a note either")
    plain_git(repo, "add", "-f", "-A")
    plain_git(repo, "commit", "-q", "-m", "odd files")
    result = fleet.now("a")
    assert result.exit_code == 0, result.output
    assert not [f for f in fleet.hub_files() if "odd.bin" in f or "elsewhere" in f]
    assert "not a note" not in hub_text(fleet) and not [f for f in fleet.tracked("a") if "odd.bin" in f or "elsewhere" in f]


def test_a_note_from_another_machine_that_was_changed_here_to_hold_a_secret_goes_back_to_the_hubs_text(fleet):
    two(fleet)
    fleet.add("b", "Note from b")
    for n in "bab":
        assert fleet.now(n).exit_code == 0
    rel = md(fleet, "a")[0]
    on_main = len([f for f in fleet.hub_files() if f.endswith(".md")])
    edit_shared(fleet, "a", rel, lambda t: t + f"\ntoken {SECRET}\n")                # a's copy of b's note now holds a secret
    result = fleet.now("a")
    assert result.exit_code == 1 and fleet.status("a")["sync"]["push_refused"] == 1
    assert SECRET not in (fleet.outbox_dir("a") / rel).read_text() and "Note from b" in (fleet.outbox_dir("a") / rel).read_text()
    assert len([f for f in fleet.hub_files() if f.endswith(".md")]) == on_main     # main keeps b's text, and nothing was deleted for all
    assert SECRET not in hub_text(fleet)


def test_the_commit_that_replaces_the_unpushed_ones_keeps_their_confirmations(fleet):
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


def test_the_refused_paths_to_the_hub_are_judged_too(fleet):
    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    tree = plain_git(fleet.hub, "rev-parse", "main^{tree}").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", plain_git(fleet.hub, "commit-tree", tree, "-m", "nobody signed this").strip())
    result = fleet.now("a")                                                          # main's tip is not trusted: only the branch may go
    assert result.exit_code == 1 and KEY not in hub_text(fleet)
    plain_git(fleet.hub, "update-ref", "-d", "refs/heads/main")                      # and a deleted main: the same
    assert fleet.now("a").exit_code == 1 and KEY not in hub_text(fleet)


def test_nothing_is_pushed_that_was_not_judged_right_before(fleet):
    two(fleet)
    fleet.add("a", "First")
    fleet.use("a")
    repo = fleet.outbox_dir("a")
    head = plain_git(repo, "rev-parse", "HEAD").strip()
    plain_git(fleet.tmp, "init", "-q", "--bare", "-b", "main", str(fleet.hub))
    outbox_sync._APPROVED.clear()
    with pytest.raises(outbox.OutboxError):
        outbox_sync._transfer(repo, "push", fleet.hub, f"{head}:refs/heads/x")
    assert plain_git(fleet.hub, "for-each-ref").strip() == ""


def test_what_the_hub_has_is_not_judged_again_and_no_verdict_is_remembered(fleet, monkeypatch):
    two(fleet)
    for n in range(3):
        fleet.add("a", f"Note {n}")
    assert fleet.now("a").exit_code == 0
    calls = []
    real = outbox_merge._why_not
    monkeypatch.setattr(outbox_merge, "_why_not", lambda *a, **k: calls.append(a[3]) or real(*a, **k))
    assert fleet.now("a").exit_code == 0 and calls == []                             # nothing new to send
    fleet.add("a", "A new note")
    assert fleet.now("a").exit_code == 0 and len(calls) == 1                         # only the new note
    fleet.use("a")
    repo = fleet.outbox_dir("a")
    head = plain_git(repo, "rev-parse", "HEAD").strip()
    hits = []
    scan = lambda text: hits.append(1) or None  # noqa: E731
    policy = outbox_sync.outbound.load_stored_policy()
    assert outbox_sync._judge_new_content(repo, head, policy, scan, []) == {}        # everything, from scratch ...
    first = len(hits)
    assert outbox_sync._judge_new_content(repo, head, policy, scan, []) == {} and len(hits) == 2 * first   # ... every time


def test_a_scanner_that_appears_later_judges_what_was_never_pushed(fleet):
    two(fleet)
    fleet.add("a", "First")
    fleet.use("a")
    repo = fleet.outbox_dir("a")
    put(fleet, "a", "\nZZLEAK marker\n")
    head = plain_git(repo, "rev-parse", "HEAD").strip()
    policy = outbox_sync.outbound.load_stored_policy()
    assert outbox_sync._judge_new_content(repo, head, policy, None, []) == {}        # no scanner yet: the built-in patterns pass it
    found = outbox_sync._judge_new_content(repo, head, policy, lambda t: "secret:fake" if "ZZLEAK" in t else None, [])
    assert set(found.values()) == {"secret:fake"}                                     # the scanner that came later is not bypassed


def test_notes_taken_from_main_are_not_part_of_what_a_machine_sends(fleet, monkeypatch):
    two(fleet)
    for n in range(4):
        fleet.add("b", f"B note {n}")
    assert fleet.now("b").exit_code == 0
    calls = []
    real = outbox_merge._why_not
    monkeypatch.setattr(outbox_merge, "_why_not", lambda *a, **k: calls.append(a[3]) or real(*a, **k))
    fleet.add("a", "One of a's own")
    sent = []
    real_judge = outbox_sync._judge_new_content
    monkeypatch.setattr(outbox_sync, "_judge_new_content", lambda *a, **k: (lambda r: sent.append(1) or r)(real_judge(*a, **k)))
    assert fleet.now("a").exit_code == 0
    assert md(fleet, "a") and not [c for c in calls if "b-note" in str(c) and sent == []]
    assert sent and len([c for c in calls if "b-note" in str(c)]) == 8                # the merge judged the four notes and sidecars once, the sender never again


@pytest.mark.parametrize("entry", [
    ("url.https://evil.example/.insteadOf", "/hub"), ("url.https://evil.example/.pushInsteadOf", "/hub"),
    ("core.sshCommand", "touch /tmp/x"), ("http.proxy", "http://127.0.0.1:1"), ("include.path", "/tmp/other"),
    ("http.https://example.com/.proxy", "http://127.0.0.1:1"), ("http.sslVerify", "false"), ("http.https://example.com/.sslVerify", "false"),
])
def test_a_transfer_is_refused_when_the_outbox_config_could_redirect_it(fleet, entry):
    two(fleet)
    fleet.add("a", "First")
    plain_git(fleet.outbox_dir("a"), "config", "--local", *entry)
    result = fleet.now("a")
    assert result.exit_code == 2 and "git config" in result.output
    assert plain_git(fleet.hub, "for-each-ref").strip() == ""


def test_a_note_excluded_after_a_commit_is_not_in_the_history_the_next_sync_sends(fleet):
    two(fleet)
    fleet.add("a", "Project note", project="projx")
    (fleet.state("a") / "reflect.toml").write_text('[sync]\nenabled = true\nallow_without_gitleaks = true\nexclude_projects = ["projx"]\n')
    done = fleet.sync("a", "policy", "--refresh")
    assert done.exit_code == 0 and "what was shared once was shared" in done.output
    assert fleet.now("a").exit_code == 0
    assert "Project note" not in hub_text(fleet)                                       # the note was never pushed: it is not in the history


def test_a_note_that_was_already_pushed_stays_in_the_hubs_history_and_the_output_says_so(fleet):
    two(fleet)
    fleet.add("a", "Project note", project="projx")
    assert fleet.now("a").exit_code == 0
    (fleet.state("a") / "reflect.toml").write_text('[sync]\nenabled = true\nallow_without_gitleaks = true\nexclude_projects = ["projx"]\n')
    done = fleet.sync("a", "policy", "--refresh")
    assert "what was shared once was shared" in done.output
    assert fleet.now("a").exit_code == 0 and md(fleet, "a") == []
    assert "Project note" in hub_text(fleet)                                          # taken out of the files, not out of the history


def test_a_rekeyed_machine_does_not_carry_the_unpushed_history_either(fleet, monkeypatch):
    from click.testing import CliRunner

    from reflect_kb.cli import sync_cli
    from reflect_kb.cli.learnings_cli import cli

    two(fleet)
    fleet.add("a", "First")
    assert fleet.now("a").exit_code == 0
    rel = put(fleet, "a", f"\naws_access_key_id = {KEY}\n")
    edit_shared(fleet, "a", rel, lambda t: t.replace(KEY, "removed"))
    monkeypatch.setattr(sync_cli, "_interactive", lambda: True)
    fleet.use("a")
    assert CliRunner().invoke(cli, ["sync", "rekey"]).exit_code == 0                 # one commit with the current tree
    fleet.auto_trust = False
    fleet.now("a")
    assert KEY not in hub_text(fleet)


# ---------------------------------------------------------------- the lead's four leaks

MARK = "HELDMARKER77"


def hub_log_text(f, hub=None):
    return plain_git(hub or f.hub, "log", "-p", "--all", "--no-color", "-m", check=False)


def base(f):
    make(f, "a")
    f.add("a", "First")
    assert f.now("a").exit_code == 0
    return f.outbox_dir("a"), md(f, "a")[0]


def commit(repo, *rels, message="edit"):
    plain_git(repo, "add", "-f", "--", *rels)
    plain_git(repo, "commit", "-q", "-m", message)


def test_twin_held_files_are_both_removed(fleet):
    repo, _rel = base(fleet)
    for name in ("x1.txt", "x2.txt"):
        (repo / name).write_text(MARK)
    commit(repo, "x1.txt", "x2.txt")
    assert fleet.now("a").exit_code == 0
    assert MARK not in hub_log_text(fleet)


def test_the_same_text_as_a_sidecar_and_as_another_file_is_judged_at_both_paths(fleet):
    repo, rel = base(fleet)
    side = rel[:-3] + ".entities.yaml"
    (repo / side).write_text(MARK)
    (repo / "zz.txt").write_text(MARK)
    commit(repo, side, "zz.txt")
    assert fleet.now("a").exit_code == 0
    assert "zz.txt" not in plain_git(fleet.hub, "log", "--all", "--name-only", "--format=", "-m")


def test_a_secret_in_the_gitignore_does_not_go_out(fleet):
    repo, _rel = base(fleet)
    path = repo / ".gitignore"
    path.write_text(path.read_text() + f"# {KEY}\n")
    commit(repo, ".gitignore")
    fleet.now("a")
    assert KEY not in hub_log_text(fleet)


def test_a_new_empty_hub_gets_nothing_the_gate_holds_now(fleet):
    import subprocess

    repo, _rel = base(fleet)
    (repo / "old.txt").write_text(MARK)                                              # what an older gate let through
    commit(repo, "old.txt")
    head = plain_git(repo, "rev-parse", "HEAD").strip()
    branch = plain_git(repo, "symbolic-ref", "--short", "HEAD").strip()
    plain_git(repo, "push", "-q", str(fleet.hub), f"{head}:refs/heads/{branch}")    # it is on the first hub
    assert fleet.now("a").exit_code in (0, 1)
    second = fleet.tmp / "two.git"
    subprocess.run(["git", "init", "-q", "--bare", str(second)], check=True)
    fleet.sync("a", "now", "--hub", str(second))
    assert MARK not in hub_log_text(fleet, second)


def test_a_main_this_machine_does_not_trust_is_never_a_parent_or_a_source_of_the_replacement(fleet):
    repo, _rel = base(fleet)
    tree = tree_with(fleet, fleet.hub, "main", "documents/rejected-note.md", "REJECTEDTEXT from a commit nobody trusts\n")
    rejected = plain_git(fleet.hub, "commit-tree", tree, "-p", "main", "-m", "nobody signed this").strip()
    plain_git(fleet.hub, "update-ref", "refs/heads/main", rejected)
    (repo / "x1.txt").write_text(MARK)                                             # a held file in a commit nobody pushed
    commit(repo, "x1.txt")
    result = fleet.now("a")
    assert result.exit_code == 1                                                    # main's tip is not trusted: only the branch goes
    assert MARK not in hub_log_text(fleet)
    plain_git(repo, "cat-file", "-e", rejected)                                     # it was fetched, as data
    assert plain_git(repo, "merge-base", "--is-ancestor", rejected, "HEAD", check=False) == "" and \
        subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", rejected, "HEAD"]).returncode != 0
    assert "REJECTEDTEXT" not in plain_git(repo, "grep", "-l", "REJECTEDTEXT", "HEAD", check=False)
    assert "REJECTEDTEXT" not in hub_log_text(fleet, fleet.hub).split("nobody signed this")[0]
