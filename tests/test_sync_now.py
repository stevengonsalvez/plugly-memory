"""sync now (slice 3b, part 2a): machines meet through a local hub repo; local paths only, no network."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from reflect_kb import outbox, outbox_merge, outbox_sync, outbox_trust, sync_merge
from reflect_kb.cli import learnings_cli
from reflect_kb.cli.learnings_cli import cli

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None or sys.platform == "win32", reason="needs git and sh")

SHIM = """#!/bin/sh
echo "$*" >> "$SHIM_LOG"
exec "$REAL_GIT" "$@"
"""
REFUSAL = "remote sync arrives in slice 4"


def plain_git(repo: Path, *args: str, check: bool = True) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    key = Path(repo).parent / "state" / "sync" / "signing" / "key"           # a machine's outbox: commit as that machine
    sign = ("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "-c", "commit.gpgsign=true") \
        if "commit" in args and key.is_file() else ()
    done = subprocess.run([GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *sign, *args], capture_output=True, text=True, env=env, check=False)
    if check and done.returncode:
        raise AssertionError(f"git {args}: {done.stderr}")
    return done.stdout


def signing(fleet, name: str) -> tuple[str, ...]:
    """git settings that sign as machine name (for a commit made by hand in the hub)."""
    key = fleet.state(name) / "sync" / "signing" / "key"
    return ("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}")


class Fleet:
    """Machines with their own KB, state dir and outbox, and one local bare hub they all sync through."""

    def __init__(self, tmp: Path, monkeypatch):
        self.tmp, self.mp = tmp, monkeypatch
        self.hub = tmp / "hub.git"
        self.log = tmp / "git.log"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "git").write_text(SHIM)
        (bin_dir / "git").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
        monkeypatch.setenv("SHIM_LOG", str(self.log))
        monkeypatch.setenv("REAL_GIT", GIT)
        for name in ("REFLECT_SYNC_ENABLED", "REFLECT_CONFIG", "REFLECT_SYNC_EXCLUDE_PROJECTS", "REFLECT_LEARNINGS_DIR",
                     "PLUGLY_MEMORY_LEARNINGS_DIR", "CLAUDE_CONFIG_DIR"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(learnings_cli, "_sync_qmd", lambda: None)

        class Engine:
            def insert_document(self, content, entities_formatted=None):
                pass

        monkeypatch.setattr(learnings_cli, "_get_graph_engine", lambda: Engine())
        self.names: list[str] = []
        self.auto_trust = True                  # machines trust each other, so these tests are about merging (see test_sync_trust)

    def trust_everyone(self, names: list[str] | None = None) -> None:
        """The owner pinned every machine on every other and each machine confirmed the others in a signed commit, so
        all of them may write main (test_sync_trust is about how that happens for real)."""
        keys = {}
        for n in names or self.names:
            folder = self.state(n) / "sync"
            if (folder / "signing" / "key.pub").is_file() and (folder / "host-id").is_file():
                keys[n] = ((folder / "host-id").read_text().strip(),
                           outbox_trust.fingerprint((folder / "signing" / "key.pub").read_text()))
        for n in keys:
            confirmed = {fp: hid for m, (hid, fp) in keys.items() if m != n}
            path = self.state(n) / "sync" / "trust.json"
            current = json.loads(path.read_text()) if path.exists() else {"accepted": ""}
            path.write_text(json.dumps({"confirmed": confirmed, "revoked": {}, "accepted": current.get("accepted", "")}))
            self.use(n)
            repo = self.outbox_dir(n)
            for m, (hid, fp) in keys.items():
                if m == n or (outbox_trust.own_fingerprint(), hid, fp) in [t[:3] for t in outbox_trust._trailers(repo, ["HEAD"])[0]]:
                    continue
                rel = f"hosts/{hid}.yaml"
                (repo / "hosts").mkdir(exist_ok=True)
                (repo / rel).write_text((self.outbox_dir(m) / rel).read_text())
                outbox._run_git(repo, ("add", "--", rel))
                outbox._run_git(repo, ("commit", "-q", "--allow-empty", "-m", "sync: confirm a machine", "-m",
                                       f"Sync-Confirm: {hid} {fp}"))

    # -- machines
    def root(self, name: str) -> Path:
        return self.tmp / f"m-{name}"

    def kb(self, name: str) -> Path:
        return self.root(name) / "kb"

    def state(self, name: str) -> Path:
        return self.root(name) / "state"

    def outbox_dir(self, name: str) -> Path:
        return self.root(name) / "outbox"

    def make(self, name: str, copy_of: str | None = None, exclude: str = "") -> None:
        (self.root(name) / "home").mkdir(parents=True)
        self.state(name).mkdir()
        if copy_of:
            shutil.copytree(self.kb(copy_of), self.kb(name))
        else:
            (self.kb(name) / "documents").mkdir(parents=True)
        text = "[sync]\nenabled = true\nallow_without_gitleaks = true\n" + (f'exclude_projects = ["{exclude}"]\n' if exclude else "")
        (self.state(name) / "reflect.toml").write_text(text)
        self.names.append(name)

    def use(self, name: str) -> None:
        self.mp.setenv("HOME", str(self.root(name) / "home"))
        self.mp.setenv("GLOBAL_LEARNINGS_PATH", str(self.kb(name)))
        self.mp.setenv("REFLECT_STATE_DIR", str(self.state(name)))
        self.mp.setattr(learnings_cli, "DEFAULT_REPO_PATH", self.root(name) / "home" / ".learnings")
        self.mp.chdir(self.tmp)

    def sync(self, name: str, *args: str):
        hub_arg = args[args.index("--hub") + 1] if "--hub" in args else "/"
        if self.auto_trust and args[:1] == ("now",) and hub_arg.startswith(("/", "file:///")):
            self.trust_everyone()
        self.use(name)
        result = CliRunner().invoke(cli, ["sync", *args])
        if result.exception and not isinstance(result.exception, SystemExit):
            raise result.exception                                     # a crash is a failure, not an exit code
        return result

    def init(self, name: str, *extra: str) -> None:
        result = self.sync(name, "init", "--local", str(self.outbox_dir(name)), *extra)
        assert result.exit_code == 0, result.output

    def now(self, name: str, *extra: str, hub: Path | str | None = None):
        return self.sync(name, "now", "--hub", str(hub or self.hub), *extra)

    def add(self, name: str, title: str, body: str = "body", **extra) -> Path:
        self.use(name)
        fm = {"title": title, "category": "patterns", "key_insight": "k", **extra}
        src = self.tmp / f"src-{name}-{len(list(self.tmp.glob('src-*.md')))}.md"
        src.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body + "\n")
        result = CliRunner().invoke(cli, ["add", str(src), "--force"])
        assert result.exit_code == 0, result.output
        return src

    def note(self, name: str, title: str) -> Path:
        (found,) = [p for p in sorted((self.kb(name) / "documents").glob("*.md")) if f"title: {title}" in p.read_text()
                    or f"title: '{title}'" in p.read_text()]
        return found

    def digest(self, name: str) -> dict[str, str]:
        return {str(p.relative_to(self.kb(name))): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.kb(name).rglob("*")) if p.is_file()}

    def tracked(self, name: str, ref: str = "HEAD") -> list[str]:
        return plain_git(self.outbox_dir(name), "ls-tree", "-r", "--name-only", ref).split()

    def hub_files(self) -> list[str]:
        return plain_git(self.hub, "ls-tree", "-r", "--name-only", "main").split()

    def git_calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def status(self, name: str) -> dict:
        out = self.sync(name, "status", "--json").output
        return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]


@pytest.fixture
def fleet(tmp_path, monkeypatch) -> Fleet:
    return Fleet(tmp_path, monkeypatch)


def two_machines(fleet: Fleet) -> None:
    for name in ("a", "b"):
        fleet.make(name)
        fleet.init(name)


# ---------------------------------------------------------------- only local hubs


@pytest.mark.parametrize("url", [
    "https://example.com/kb.git", "ssh://git@example.com/kb.git", "git@example.com:kb.git", "git://example.com/kb.git",
    "ext::sh -c 'touch /tmp/x'", "file://remote-host/srv/kb.git", "http://localhost/kb.git",
])
def test_a_hub_that_is_not_a_local_path_is_refused_before_any_git_runs(fleet, url):
    two_machines(fleet)
    calls = len(fleet.git_calls())
    result = fleet.now("a", hub=url)
    assert result.exit_code == 2 and REFUSAL in result.output
    assert len(fleet.git_calls()) == calls                           # not even a probe
    assert not fleet.hub.exists()


def test_a_file_url_to_a_local_path_is_accepted(fleet):
    two_machines(fleet)
    fleet.add("a", "From a")
    result = fleet.now("a", hub=f"file://{fleet.hub}")
    assert result.exit_code == 0, result.output
    assert any("documents/" in f for f in fleet.hub_files())


def test_every_transfer_is_a_local_path_with_network_protocols_off(fleet):
    two_machines(fleet)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    moves = [c for c in fleet.git_calls() if any(f" {w} " in f" {c} " for w in ("fetch", "push", "ls-remote"))]   # ls-remote: the tips, asked of the hub itself
    assert moves
    for call in moves:
        assert "protocol.allow=never" in call and "protocol.file.allow=always" in call, call
        assert str(fleet.hub) in call and "://" not in call, call
    assert not [c for c in fleet.git_calls() if any(w in c.split() for w in ("clone", "remote", "pull"))]


def test_a_hook_in_the_hub_never_runs(fleet):
    two_machines(fleet)
    plain_git(fleet.tmp, "init", "-q", "--bare", "-b", "main", str(fleet.hub))
    marker = fleet.tmp / "hook-ran"
    hook = fleet.hub / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    assert not marker.exists()


@pytest.mark.parametrize("make", ["file", "plain_dir", "inside_kb", "outbox_itself"])
def test_a_hub_that_is_not_a_fit_folder_is_refused(fleet, make):
    two_machines(fleet)
    hub = {"file": fleet.tmp / "afile", "plain_dir": fleet.tmp / "plain",
           "inside_kb": fleet.kb("a") / "hub", "outbox_itself": fleet.outbox_dir("a")}[make]
    if make == "file":
        hub.write_text("x")
    if make == "plain_dir":
        hub.mkdir()
        (hub / "stuff.txt").write_text("x")
    result = fleet.now("a", hub=hub)
    assert result.exit_code == 2, result.output


# ---------------------------------------------------------------- machines meet


def test_two_machines_get_each_others_notes_through_the_hub_both_ways(fleet):
    two_machines(fleet)
    fleet.add("a", "Learned on a")
    fleet.add("b", "Learned on b")
    before = {n: fleet.digest(n) for n in ("a", "b")}

    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0                             # b merges what a shared, then adds its own
    assert fleet.now("a").exit_code == 0                             # a now receives b's note

    a_files, b_files = set(fleet.tracked("a")), set(fleet.tracked("b"))
    docs = lambda files: {f for f in files if f.startswith("documents/") and f.endswith(".md")}
    assert len(docs(a_files)) == 2 and docs(a_files) == docs(b_files) == docs(set(fleet.hub_files()))
    for name in ("a", "b"):                                          # shared copies never land in a local KB
        assert fleet.digest(name) == before[name]
        assert len(list((fleet.kb(name) / "documents").glob("*.md"))) == 1


def test_three_machines_converge_on_the_same_files(fleet):
    for name in ("a", "b", "c"):
        fleet.make(name)
        fleet.init(name)
        fleet.add(name, f"Learned on {name}")
    for _ in range(2):
        for name in ("a", "b", "c"):
            assert fleet.now(name).exit_code == 0
    trees = [sorted(f for f in fleet.tracked(n) if f.startswith("documents/") and f.endswith(".md")) for n in ("a", "b", "c")]
    assert trees[0] == trees[1] == trees[2] and len(trees[0]) == 3


def test_both_machines_editing_the_same_note_converge_with_a_record(fleet):
    fleet.make("a")
    fleet.init("a")
    fleet.add("a", "Shared note", tag="start", owner="x")
    fleet.make("b", copy_of="a")
    fleet.init("b", "--commit-existing")
    assert fleet.sync("a", "init", "--commit-existing").exit_code == 0
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    uid = yaml.safe_load(fleet.note("a", "Shared note").read_text().split("---")[1])["uid"]
    fleet.add("a", "Shared note", tag="from-a", owner="x", uid=uid)
    fleet.add("b", "Shared note", tag="from-b", owner="x", uid=uid)

    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0
    assert fleet.now("a").exit_code == 0

    files = {n: {f: (fleet.outbox_dir(n) / f).read_text() for f in fleet.tracked(n)
                 if f.startswith(("documents/", "conflicts/"))} for n in ("a", "b")}
    assert files["a"] == files["b"]
    assert any(f.startswith("conflicts/") for f in files["a"])
    assert not any("<<<<<<<" in t or ">>>>>>>" in t for t in files["a"].values())
    assert fleet.status("b")["sync"]["conflicts"] >= 1


def test_neighbouring_key_edits_are_counted_as_false_conflicts(fleet):
    fleet.make("a")
    fleet.init("a")
    fleet.add("a", "Shared note", tag="start", owner="x")
    fleet.make("b", copy_of="a")
    fleet.init("b", "--commit-existing")
    assert fleet.sync("a", "init", "--commit-existing").exit_code == 0
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    uid = yaml.safe_load(fleet.note("a", "Shared note").read_text().split("---")[1])["uid"]
    stamp = "2026-01-01T00:00:00Z"                                    # one fixed time: the edits' own generated.at (the source file's mtime) would differ when a second ticks over
    fleet.add("a", "Shared note", tag="changed-on-a", owner="x", uid=uid, created=stamp)
    fleet.add("b", "Shared note", tag="start", owner="changed-on-b", uid=uid, created=stamp)
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    report = fleet.status("b")["sync"]
    assert report["false_conflicts"] == 1 and report["conflicts"] == 0 and report["syncs"] == 2
    assert report["last_sync"] and report["hub"] is True


def test_a_second_sync_with_nothing_new_changes_nothing(fleet):
    two_machines(fleet)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    head, hub_head = plain_git(fleet.outbox_dir("a"), "rev-parse", "HEAD"), plain_git(fleet.hub, "rev-parse", "main")
    assert fleet.sync("a", "now").exit_code == 0                      # the hub is remembered
    assert plain_git(fleet.outbox_dir("a"), "rev-parse", "HEAD") == head
    assert plain_git(fleet.hub, "rev-parse", "main") == hub_head


def test_main_never_holds_a_conflict_marker_after_any_sync(fleet):
    two_machines(fleet)
    fleet.add("a", "From a", body="<<<<<<< not a marker of ours\nquoted\n")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    out = plain_git(fleet.hub, "grep", "-n", "-E", "^(<{7}|>{7})( |$)", "main", check=False)
    assert "conflicts/" not in out                                   # a note that quotes markers is data; records are clean


# ---------------------------------------------------------------- when things go wrong


def test_a_main_that_moves_between_the_fetch_and_the_push_is_retried(fleet, monkeypatch):
    from reflect_kb import outbox_sync

    two_machines(fleet)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    fleet.add("b", "From b")
    real = outbox_sync._transfer
    moved = []

    def main_moves_first(repo, op, hub, *refspecs, **kw):
        if op == "push" and any(r.endswith(":refs/heads/main") for r in refspecs) and not moved:
            moved.append(1)
            tree = plain_git(fleet.hub, "rev-parse", "main^{tree}").strip()
            new = plain_git(fleet.hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", "main", "-m", "someone else").strip()
            plain_git(fleet.hub, "update-ref", "refs/heads/main", new)
        return real(repo, op, hub, *refspecs, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_sync, "_transfer", main_moves_first)
        result = fleet.now("b")
    assert result.exit_code == 0, result.output
    assert plain_git(fleet.hub, "merge-base", "--is-ancestor", plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD").strip(),
                     "main", check=False) == ""
    assert len([f for f in fleet.hub_files() if f.startswith("documents/") and f.endswith(".md")]) == 2


def test_a_main_that_always_moves_ends_in_a_bounded_error(fleet, monkeypatch):
    from reflect_kb import outbox_sync

    two_machines(fleet)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    fleet.add("b", "From b")
    real = outbox_sync._transfer
    pushes = []

    def always_moves(repo, op, hub, *refspecs, **kw):
        if op == "push" and any(r.endswith(":refs/heads/main") for r in refspecs):
            pushes.append(1)
            tree = plain_git(fleet.hub, "rev-parse", "main^{tree}").strip()
            new = plain_git(fleet.hub, *signing(fleet, "a"), "commit-tree", "-S", tree, "-p", "main", "-m", f"move {len(pushes)}").strip()
            plain_git(fleet.hub, "update-ref", "refs/heads/main", new)
        return real(repo, op, hub, *refspecs, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_sync, "_transfer", always_moves)
        result = fleet.now("b")
    assert result.exit_code == 1 and "busy" in result.output
    assert len(pushes) <= outbox_sync.RETRIES + 1


def test_a_merge_that_fails_pushes_nothing(fleet, monkeypatch):
    two_machines(fleet)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    hub_head = plain_git(fleet.hub, "rev-parse", "main")
    fleet.add("b", "From b")
    with monkeypatch.context() as patch:
        patch.setattr(outbox_merge, "merge_ref", lambda *a, **k: outbox_merge.MergeResult(False, "unresolved"))
        result = fleet.now("b")
    assert result.exit_code == 1 and "unresolved" in result.output
    assert plain_git(fleet.hub, "rev-parse", "main") == hub_head
    assert "refs/heads/host/" not in plain_git(fleet.hub, "for-each-ref", "--format=%(refname)").replace(
        f"refs/heads/host/{(fleet.state('a') / 'sync' / 'host-id').read_text().strip()}", "")


def test_sync_now_refuses_while_a_per_folder_or_per_process_setting_exists(fleet, monkeypatch):
    two_machines(fleet)
    monkeypatch.setenv("REFLECT_SYNC_EXCLUDE_PROJECTS", "x")
    result = fleet.now("a")
    assert result.exit_code == 2 and not fleet.hub.exists()


def test_sync_now_needs_an_outbox(fleet):
    fleet.make("a")
    result = fleet.now("a")
    assert result.exit_code == 2 and "sync init" in result.output


def test_what_this_machine_excludes_is_not_taken_from_the_hub(fleet):
    fleet.make("a")
    fleet.init("a")
    fleet.make("b", exclude="secretproj")
    fleet.init("b")
    fleet.add("a", "Secret on a", project="secretproj")
    fleet.add("a", "Open on a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    names = [f for f in fleet.tracked("b") if f.endswith(".md")]
    assert len(names) == 1 and "open-on-a" in names[0]
    assert fleet.status("b")["sync"]["dropped"] >= 1                 # the note (and its sidecar), counted, never named
    assert not [f for f in fleet.tracked("b") if "secret" in f]


# ---------------------------------------------------------------- leftovers from part 1


def test_a_sidecar_whose_note_the_other_machine_removed_goes_with_it(fleet):
    two_machines(fleet)
    fleet.add("a", "Has a sidecar", body="Redis and Postgres are tools. " * 5)
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    sidecars = [f for f in fleet.tracked("b") if f.endswith(".entities.yaml")]
    if not sidecars:
        pytest.skip("no sidecar was generated for this note")
    note_rel = sidecars[0][: -len(".entities.yaml")] + ".md"
    plain_git(fleet.outbox_dir("a"), "rm", "-q", "--", note_rel)                      # the other machine drops only the note
    plain_git(fleet.outbox_dir("a"), "commit", "-q", "-m", "remove note")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert note_rel not in fleet.tracked("b") and sidecars[0] not in fleet.tracked("b")


def test_only_the_hash_form_of_a_session_id_is_masked_when_judging_a_copy():
    assert outbox_merge._idempotent_form("session_id: c8d9cf2851b3\n") == outbox_merge._idempotent_form("session_id: e9e9b277862a\n")
    assert outbox_merge._idempotent_form("session_id: sess-123\n") != outbox_merge._idempotent_form("session_id: sess-456\n")
    assert outbox_merge._idempotent_form("session_id: 'c8d9cf2851b3'\n") == outbox_merge._idempotent_form("session_id: c8d9cf2851b3\n")


def test_a_pack_objects_hook_in_the_hub_config_never_runs(fleet):
    two_machines(fleet)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    marker = fleet.tmp / "packhook-ran"
    script = fleet.tmp / "packhook.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\nexec \"$@\"\n")
    script.chmod(0o755)
    plain_git(fleet.hub, "config", "uploadpack.packObjectsHook", str(script))
    assert fleet.now("b").exit_code == 0
    assert not marker.exists()
    assert any(f.endswith(".md") for f in fleet.tracked("b"))        # and the fetch still worked


def test_the_hub_is_still_remembered_after_sync_init_runs_again(fleet):
    two_machines(fleet)
    fleet.add("a", "From a")
    assert fleet.now("a").exit_code == 0
    assert fleet.sync("a", "init", "--commit-existing").exit_code == 0
    result = fleet.sync("a", "now")                                   # no --hub: the recorded one is used
    assert result.exit_code == 0, result.output
    assert fleet.status("a")["sync"]["hub"] is True


# ================================================================ one machine's "no" is not everyone's removal


def hub_notes(fleet) -> set[str]:
    return {p for p in fleet.hub_files() if p.startswith("documents/") and p.endswith(".md")}


def test_one_machines_exclusion_does_not_remove_the_note_for_everyone(fleet):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    fleet.make("c")
    for n in "abc":
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    assert fleet.now("a").exit_code == 0
    on_a = {p for p in fleet.tracked("a") if p.endswith(".md")}
    assert on_a
    assert fleet.now("b").exit_code == 0
    assert on_a <= hub_notes(fleet)                                   # main still has it
    assert not {p for p in fleet.tracked("b") if p.endswith(".md")} & on_a    # b does not hold it
    assert fleet.now("a").exit_code == 0 and fleet.now("c").exit_code == 0
    assert on_a <= set(fleet.tracked("a")) and on_a <= set(fleet.tracked("c"))
    assert fleet.status("b")["sync"]["dropped"] >= 1                  # counted, never named


def test_a_refused_edit_does_not_put_this_machines_older_text_on_main(fleet):
    fleet.make("a")
    fleet.make("b")
    fleet.make("c")
    for n in "abc":
        fleet.init(n)
    fleet.add("a", "Shared note", project="secretproj", body="version one")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0     # b takes v1 while it is allowed
    (fleet.state("b") / "reflect.toml").write_text(
        '[sync]\nenabled = true\nallow_without_gitleaks = true\nexclude_projects = ["secretproj"]\n')
    assert fleet.sync("b", "policy", "--refresh").exit_code == 0
    uid = yaml.safe_load(fleet.note("a", "Shared note").read_text().split("---")[1])["uid"]
    fleet.add("a", "Shared note", project="secretproj", body="version two", uid=uid)
    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0                              # v2 is refused here: v1 stays, but main keeps v2
    assert fleet.now("c").exit_code == 0 and fleet.now("a").exit_code == 0
    note_rel = next(p for p in fleet.hub_files() if p.endswith(".md") and p.startswith("documents/"))
    for text in (plain_git(fleet.hub, "show", f"main:{note_rel}"), (fleet.outbox_dir("c") / note_rel).read_text(),
                 (fleet.outbox_dir("a") / note_rel).read_text()):
        assert "version two" in text and "version one" not in text


def test_a_note_another_machine_refuses_for_a_secret_stays_on_main(fleet, monkeypatch):
    # the sender is a machine without the check before a push: this test is about what the receiver does
    monkeypatch.setattr(outbox_sync, "_judge_new_content", lambda *a, **k: {})
    two_machines(fleet)
    fleet.make("c")
    fleet.init("c")
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"
    fleet.add("a", "Has a secret", body=f"token {secret}")             # a's own gate holds it...
    assert not any("has-a-secret" in p for p in fleet.tracked("a"))
    fleet.add("a", "Fine note")
    rel = "documents/forced-in.md"                                     # ...so one is slipped past a's gate by hand
    (fleet.outbox_dir("a") / "documents").mkdir(exist_ok=True)
    (fleet.outbox_dir("a") / rel).write_text(f"---\nuid: F\ntitle: forced\ncreated: 2026-01-01T00:00:00Z\n---\n\ntoken {secret}\n")
    plain_git(fleet.outbox_dir("a"), "add", "-f", "-A")
    plain_git(fleet.outbox_dir("a"), "commit", "-q", "-m", "slipped past")
    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0
    assert rel in fleet.hub_files()                                    # b's refusal did not remove it for everyone
    assert rel not in fleet.tracked("b")
    assert secret not in plain_git(fleet.outbox_dir("b"), "grep", "-l", secret, "HEAD", check=False) + "".join(
        (fleet.outbox_dir("b") / p).read_text() for p in fleet.tracked("b") if p.endswith(".md"))    # not in what b holds


def test_a_path_that_is_dropped_is_dropped_again_quietly_and_idle_syncs_make_no_commits(fleet):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    fleet.add("a", "Open")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    first = fleet.status("b")["sync"]["dropped"]
    assert first >= 1
    assert fleet.now("b").exit_code == 0                               # b meets the same path again
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert fleet.status("b")["sync"]["dropped"] == first               # not counted as new
    heads = (plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD"), plain_git(fleet.hub, "rev-parse", "main"))
    assert fleet.now("b").exit_code == 0 and fleet.now("b").exit_code == 0
    assert (plain_git(fleet.outbox_dir("b"), "rev-parse", "HEAD"), plain_git(fleet.hub, "rev-parse", "main")) == heads


def test_a_link_or_an_unsafe_name_is_not_put_back_on_main(fleet, monkeypatch):
    # the sender is a machine without the check before a push: this test is about what the receiver does
    monkeypatch.setattr(outbox_sync, "_judge_new_content", lambda *a, **k: {})
    two_machines(fleet)
    fleet.add("a", "Good note")
    assert fleet.now("a").exit_code == 0
    repo = fleet.outbox_dir("a")
    (repo / "documents" / "bad\x07name.md").write_text("---\nuid: B\n---\n\nx\n")
    (repo / "documents" / "link.md").symlink_to("good")
    (repo / "hooks").mkdir()
    (repo / "hooks" / "evil.sh").write_text("#!/bin/sh\n")
    plain_git(repo, "add", "-f", "-A")
    plain_git(repo, "commit", "-q", "-m", "junk")
    assert fleet.now("a").exit_code == 0
    assert {"documents/link.md", "hooks/evil.sh"} <= set(fleet.hub_files())
    assert fleet.now("b").exit_code == 0
    hub = set(fleet.hub_files())
    assert not hub & {"documents/link.md", "hooks/evil.sh", "documents/bad\x07name.md"}      # b may remove these for all
    assert any(p.endswith(".md") and "good-note" in p for p in hub)


def test_a_real_removal_reaches_every_machine_even_when_one_holds_the_note_back(fleet):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    fleet.make("c")
    for n in "abc":
        fleet.init(n)
    fleet.add("a", "Will be removed", project="secretproj")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0 and fleet.now("c").exit_code == 0
    rels = [p for p in fleet.tracked("c") if "will-be-removed" in p]
    assert rels
    repo = fleet.outbox_dir("a")
    for rel in rels:
        plain_git(repo, "rm", "-q", "--", rel)                         # a person or a tool on a removes it
    plain_git(repo, "commit", "-q", "-m", "removed on a")
    assert fleet.now("a").exit_code == 0
    assert not [p for p in fleet.hub_files() if "will-be-removed" in p]
    assert fleet.now("b").exit_code == 0 and fleet.now("c").exit_code == 0
    assert not [p for p in fleet.tracked("c") if "will-be-removed" in p]
    assert not [p for p in fleet.hub_files() if "will-be-removed" in p]       # b's old refusal does not bring it back


def test_a_path_this_machine_takes_later_is_no_longer_held_back(fleet):
    from reflect_kb import outbox_sync

    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    fleet.add("b", "Mine")                                                       # so that b publishes a commit of its own
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    fleet.use("b")
    assert outbox_sync.sync_now(fleet.kb("b"), fleet.hub).dropped == 0          # b meets its own publish: not new
    assert fleet.status("b")["sync"]["dropped"] >= 1
    (fleet.state("b") / "reflect.toml").write_text("[sync]\nenabled = true\nallow_without_gitleaks = true\n")
    assert fleet.sync("b", "policy", "--refresh").exit_code == 0                 # b no longer excludes the project
    assert fleet.now("b").exit_code == 0
    assert any("keep-me" in p for p in fleet.tracked("b"))
    assert fleet.status("b")["sync"]["dropped"] == 0
    assert any("keep-me" in p for p in fleet.hub_files())


# ================================================================ round 2: older copy, interrupted bookkeeping


SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"


def md(fleet, n):
    return [p for p in fleet.tracked(n) if p.endswith(".md")]


def raw_edit(fleet, name, rel, fn):
    repo = fleet.outbox_dir(name)
    path = repo / rel
    path.write_text(fn(path.read_text()))
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "raw edit")


def shared_pair(fleet):
    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    fleet.add("a", "Note one")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    (rel,) = md(fleet, "a")
    assert rel in fleet.tracked("b")
    return rel


def test_a_refused_edit_with_an_accepted_older_copy_does_not_send_the_older_text(fleet, monkeypatch):
    # the sender is a machine without the check before a push: this test is about what the receiver does
    monkeypatch.setattr(outbox_sync, "_judge_new_content", lambda *a, **k: {})
    rel = shared_pair(fleet)
    raw_edit(fleet, "a", rel, lambda t: t + "\nnew text v2 " + SECRET + "\n")        # v2 carries a secret: b refuses it
    assert fleet.now("a").exit_code == 0
    assert "v2" in plain_git(fleet.hub, "show", f"main:{rel}")
    assert fleet.now("b").exit_code == 0
    assert "v2" in plain_git(fleet.hub, "show", f"main:{rel}"), "b's older text went out as the newest"
    assert "v2" not in (fleet.outbox_dir("b") / rel).read_text()                     # and b does not hold it
    assert fleet.now("b").exit_code == 0 and fleet.now("a").exit_code == 0
    assert "v2" in plain_git(fleet.hub, "show", f"main:{rel}")                        # not after more syncs either


def test_a_note_changed_here_since_the_refusal_is_held_back_and_counted_not_overwritten_silently(fleet, monkeypatch):
    # the sender is a machine without the check before a push: this test is about what the receiver does
    monkeypatch.setattr(outbox_sync, "_judge_new_content", lambda *a, **k: {})
    rel = shared_pair(fleet)
    raw_edit(fleet, "a", rel, lambda t: t + "\nnew text v2 " + SECRET + "\n")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    raw_edit(fleet, "b", rel, lambda t: t + "\nchanged on b\n")                       # a person changed it on b meanwhile
    assert fleet.now("b").exit_code == 0
    assert "v2" in plain_git(fleet.hub, "show", f"main:{rel}")                        # the hub's version stays on main
    report = fleet.status("b")["sync"]
    assert report["dropped"] >= 1 and report["diverged"] >= 1                         # and b is told both sides changed it


def test_a_stop_after_the_merge_but_before_the_list_is_written_removes_nothing(fleet, monkeypatch):
    from reflect_kb import outbox

    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    assert fleet.now("a").exit_code == 0
    (rel,) = md(fleet, "a")
    real = outbox._write_state

    def boom(path, *args, **kw):
        if str(path).endswith("not-taken.json"):
            raise KeyboardInterrupt
        return real(path, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "_write_state", boom)
        try:
            fleet.now("b")
        except BaseException:                                                          # the stop
            pass
    assert fleet.now("b").exit_code == 0
    assert rel in plain_git(fleet.hub, "ls-tree", "-r", "--name-only", "main")


def test_the_list_is_written_before_the_merge_is_committed(fleet, monkeypatch):
    from reflect_kb import outbox

    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    assert fleet.now("a").exit_code == 0
    real = outbox.git
    seen = {}

    def spy(repo, *args, **kw):
        if args[:1] == ("commit",) and "sync: merge" in args and "when" not in seen:
            listing = fleet.state("b") / "sync" / "not-taken.json"
            seen["when"] = "keep-me" in listing.read_text()               # the path is in the list before the commit
        return real(repo, *args, **kw)

    from reflect_kb import outbox_merge

    with monkeypatch.context() as patch:
        patch.setattr(outbox_merge, "git", spy)
        assert fleet.now("b").exit_code == 0
    assert seen.get("when") is True


@pytest.mark.parametrize("damage", ["garbage", "missing", "not_a_mapping"])
def test_an_unreadable_held_back_list_stops_the_sync_and_shows_in_status(fleet, damage):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    listing = fleet.state("b") / "sync" / "not-taken.json"
    if damage == "garbage":
        listing.write_text("{not json")
    elif damage == "missing":
        listing.unlink()
    else:
        listing.write_text("[]")
    hub_head = plain_git(fleet.hub, "rev-parse", "main")
    result = fleet.now("b")
    assert result.exit_code == 1 and "held-back list" in result.output
    assert plain_git(fleet.hub, "rev-parse", "main") == hub_head                       # nothing was published on a guess
    assert fleet.status("b")["sync"]["held_list_damaged"] is True


# ================================================================ round 3: later policy, links, recovery, orphan sidecars


def on_main(fleet):
    return plain_git(fleet.hub, "ls-tree", "-r", "--name-only", "main").split()


def exclude(fleet, name, project):
    (fleet.state(name) / "reflect.toml").write_text(
        f'[sync]\nenabled = true\nallow_without_gitleaks = true\nexclude_projects = ["{project}"]\n')
    assert fleet.sync(name, "policy", "--refresh").exit_code == 0


def test_a_stricter_policy_later_does_not_remove_a_note_that_came_from_another_machine(fleet):
    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    (rel,) = md(fleet, "a")
    assert rel in fleet.tracked("b")
    exclude(fleet, "b", "secretproj")
    assert fleet.now("b").exit_code == 0
    assert rel in on_main(fleet)                                      # b's new setting is b's view only
    assert rel not in fleet.tracked("b")                              # b no longer holds it
    assert fleet.status("b")["sync"]["dropped"] >= 1
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert rel in on_main(fleet)


def test_a_stricter_policy_later_still_removes_what_this_machine_shared_itself(fleet):
    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    fleet.add("b", "My own", project="secretproj")
    assert fleet.now("b").exit_code == 0
    (rel,) = md(fleet, "b")
    assert rel in on_main(fleet)
    exclude(fleet, "b", "secretproj")                                 # the owner takes it back
    assert fleet.now("b").exit_code == 0
    assert rel not in on_main(fleet)


def test_a_held_back_path_that_becomes_a_link_on_main_is_not_put_back(fleet):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Held", project="secretproj")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    (rel,) = md(fleet, "a")
    repo = fleet.outbox_dir("a")
    (repo / rel).unlink()
    (repo / rel).symlink_to("../x")
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "now a link")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert "120000" not in plain_git(fleet.hub, "ls-tree", "-r", "main")


def test_a_half_finished_merge_is_cleaned_up_before_the_held_back_paths_are_looked_at_again(fleet, monkeypatch):
    from reflect_kb import outbox_merge

    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    fleet.add("a", "Another")
    assert fleet.now("a").exit_code == 0
    (fleet.state("b") / "reflect.toml").write_text("[sync]\nenabled = true\nallow_without_gitleaks = true\n")
    assert fleet.sync("b", "policy", "--refresh").exit_code == 0                       # the policy hash changed
    repo = fleet.outbox_dir("b")
    plain_git(repo, "fetch", "-q", str(fleet.hub), "+refs/heads/main:refs/sync/main")
    plain_git(repo, "merge", "--no-ff", "--no-commit", "refs/sync/main", check=False)  # a crash left a merge in progress
    assert (repo / ".git" / "MERGE_HEAD").exists()
    real = outbox_merge.retake
    seen = []

    def spy(repo_, *args, **kw):
        seen.append((repo_ / ".git" / "MERGE_HEAD").exists())
        return real(repo_, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(outbox_merge, "retake", spy)
        assert fleet.now("b").exit_code == 0
    assert seen == [False]
    assert not (repo / ".git" / "MERGE_HEAD").exists()


def test_a_sidecar_without_its_note_is_not_kept_or_put_back(fleet):
    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    fleet.add("a", "Has a sidecar", body="Redis and Postgres are tools. " * 5)
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    sidecars = [p for p in fleet.tracked("a") if p.endswith(".entities.yaml")]
    if not sidecars:
        pytest.skip("no sidecar was generated for this note")
    side = sidecars[0]
    note_rel = side[: -len(".entities.yaml")] + ".md"
    repo = fleet.outbox_dir("a")
    plain_git(repo, "rm", "-q", "--", note_rel)                                          # the note is removed on a...
    (repo / side).write_text((repo / side).read_text() + "# edited alone\n")             # ...and only its sidecar edited
    plain_git(repo, "add", "-A")
    plain_git(repo, "commit", "-q", "-m", "orphan sidecar")
    assert fleet.now("a").exit_code == 0
    assert fleet.now("b").exit_code == 0
    assert note_rel not in fleet.tracked("b") and side not in fleet.tracked("b")
    assert side not in on_main(fleet) and note_rel not in on_main(fleet)


def test_a_note_with_an_imported_provenance_string_reaches_the_other_machine(fleet):
    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    home = fleet.root("a") / "home"
    fleet.add("a", "Imported", project="app",
              provenance=f"claude auto-memory: {home}/code/app/mem/a.md (content_hash ab12cd34)")
    (rel,) = md(fleet, "a")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert rel in on_main(fleet) and rel in fleet.tracked("b")                    # the receiving gate takes the shared copy
    text = plain_git(fleet.outbox_dir("b"), "show", f"HEAD:{rel}")
    assert "claude auto-memory: mem/a.md (content_hash ab12cd34)" in text and str(home) not in text
