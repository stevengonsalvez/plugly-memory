"""Tests for plugin/launchd/migrate-launchd.sh.

Runs on Linux CI: `launchctl` and `plutil` are PATH shims. The launchctl shim keeps
loaded/disabled state as files, logs every call, and can be told to fail specific
operations; the plutil shim lints with a real plist parser. Assertions are on
filesystem and (shim) launchd state, not on diagnostic wording.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import procgroup
import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "plugin" / "launchd" / "migrate-launchd.sh"
TEMPLATES = REPO / "plugin" / "launchd"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32"
    or shutil.which("bash") is None
    or shutil.which("awk") is None
    or shutil.which("perl") is None
    or not (shutil.which("shasum") or shutil.which("sha256sum")),
    reason="needs bash, awk, perl and a sha256 tool",
)

LAUNCHCTL = r"""#!/usr/bin/env bash
S="$STUB_STATE"; mkdir -p "$S/loaded" "$S/disabled" "$S/enabled"
echo "launchctl $*" >> "$S/log"
label_of() { grep -A1 '<key>Label</key>' "$1" | sed -n 's|.*<string>\(.*\)</string>.*|\1|p' | head -1; }
case "$1" in
  print)
    [ -e "$S/fail_print/${2##*/}" ] && { echo "launchctl: print failed" >&2; exit 1; }
    [ -e "$S/loaded/${2##*/}" ] && exit 0
    echo "Could not find service \"${2##*/}\" in domain for user gui: 501" >&2; exit 113 ;;
  print-disabled)
    [ -e "$S/fail_print_disabled" ] && { echo "launchctl: print-disabled failed" >&2; exit 1; }
    echo "disabled services = {"
    for f in "$S/disabled"/*; do [ -e "$f" ] && echo "    \"$(basename "$f")\" => disabled"; done
    for f in "$S/enabled"/*; do [ -e "$f" ] && echo "    \"$(basename "$f")\"   =>   enabled"; done
    echo "}" ;;
  bootout)
    if [ -e "$S/fail_bootout/${2##*/}" ]; then
      [ -e "$S/print_breaks_after_failed_bootout" ] && mkdir -p "$S/fail_print" && touch "$S/fail_print/${2##*/}"
      echo "Boot-out failed: 5: Input/output error" >&2; exit 5
    fi
    rm -f "$S/loaded/${2##*/}" ;;
  bootstrap)
    [ -f "$3" ] || { echo "Bootstrap failed: no such plist" >&2; exit 5; }
    l=$(label_of "$3")
    [ -e "$S/fail_bootstrap/$l" ] && { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }
    [ -e "$S/disabled/$l" ] && { echo "service is disabled" >&2; exit 5; }
    touch "$S/loaded/$l" ;;
  enable) rm -f "$S/disabled/${2##*/}"; mkdir -p "$S/enabled"; touch "$S/enabled/${2##*/}" ;;
  disable) rm -f "$S/enabled/${2##*/}"; touch "$S/disabled/${2##*/}" ;;
  *) exit 64 ;;
esac
"""

PLUTIL = r"""#!/usr/bin/env bash
[ "$1" = "-lint" ] || exit 64
[ -e "$STUB_STATE/fail_lint" ] && { echo "$2: Invalid" >&2; exit 1; }
python3 -c 'import sys, plistlib; plistlib.load(open(sys.argv[1], "rb"))' "$2" 2>&1 || exit 1
"""


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.state = tmp / "state"
        self.la = tmp / "LaunchAgents"
        self.bak = tmp / "bak"
        self.lockfile = tmp / "home" / ".plugly-memory" / ".migrate-launchd.501.lock"
        self.link = tmp / "home" / "plugin-root"
        self.root = tmp / "cache" / "plugly-memory" / "plugly-memory" / "6.1.0"
        shim = tmp / "shims"
        for d in (self.state, self.la, shim, self.root / "hooks", self.root / "launchd"):
            d.mkdir(parents=True)
        (self.root / "hooks" / "reflect-drain-bg.sh").write_text("#!/bin/sh\n")
        for t in TEMPLATES.glob("com.plugly-memory.*.plist"):
            shutil.copy(t, self.root / "launchd" / t.name)
        for name, body in (("launchctl", LAUNCHCTL), ("plutil", PLUTIL)):
            (shim / name).write_text(body)
            (shim / name).chmod(0o755)
        real = shutil.which("sha256sum")
        body = (f'#!/usr/bin/env bash\n[ -e "$STUB_STATE/fail_hash" ] && exit 1\n[ -e "$STUB_STATE/garbage_hash" ] && {{ echo; exit 0; }}\nshift 2\nexec {real} "$@"\n'
                if real else
                f'#!/usr/bin/env bash\n[ -e "$STUB_STATE/fail_hash" ] && exit 1\n[ -e "$STUB_STATE/garbage_hash" ] && {{ echo; exit 0; }}\nexec {shutil.which("shasum")} "$@"\n')
        (shim / "shasum").write_text(body)
        (shim / "shasum").chmod(0o755)
        self.shim = shim

    # --- fixtures -----------------------------------------------------------
    def legacy(self, name: str, *, loaded: bool = True, disabled: bool = False) -> None:
        label = f"com.reflect.{name}"
        shutil.copy(TEMPLATES / f"{label}.plist", self.la / f"{label}.plist")
        if loaded:
            self.flag(f"loaded/{label}")
        if disabled:
            self.flag(f"disabled/{label}")

    def flag(self, rel: str) -> None:
        p = self.state / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()

    def unflag(self, rel: str) -> None:
        (self.state / rel).unlink()

    # --- running ------------------------------------------------------------
    def env_vars(self) -> dict[str, str]:
        return {
            **os.environ,
            "PATH": f"{self.shim}{os.pathsep}{os.environ['PATH']}",
            "STUB_STATE": str(self.state),
            "HOME": str(self.tmp / "home"),
            "TMPDIR": str(self.tmp),
        }

    def run(self, *args: str, link: Path | None = None) -> subprocess.CompletedProcess:
        cmd = ["bash", str(SCRIPT), "--launch-agents", str(self.la), "--backup-dir", str(self.bak),
               "--uid", "501", "--plugin-link", str(link or self.link), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=self.env_vars(), timeout=60)

    def raw(self, *args: str, cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SCRIPT), "--uid", "501", *args], capture_output=True,
                              text=True, env=self.env_vars(), cwd=cwd, timeout=60)

    def migrate(self, **kw) -> subprocess.CompletedProcess:
        return self.run("--plugin-root", str(self.root), **kw)

    def rollback(self) -> subprocess.CompletedProcess:
        return self.run("--rollback")

    # --- observed state -----------------------------------------------------
    def la_files(self) -> list[str]:
        return sorted(p.name for p in self.la.iterdir())

    def la_bytes(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in self.la.iterdir()}

    def _names(self, sub: str) -> list[str]:
        d = self.state / sub
        return sorted(p.name for p in d.iterdir()) if d.exists() else []

    def loaded(self) -> list[str]:
        return self._names("loaded")

    def disabled(self) -> list[str]:
        return self._names("disabled")

    def calls(self) -> list[str]:
        log = self.state / "log"
        return log.read_text().splitlines() if log.exists() else []

    def mutating_calls(self) -> list[str]:
        return [c for c in self.calls() if c.split()[1] in ("bootout", "bootstrap", "enable", "disable")]

    def manifest(self) -> Path:
        return self.bak / "manifest"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def untouched(env: Env) -> None:
    assert env.mutating_calls() == []
    assert not env.bak.exists() and not env.link.exists()


# --- discovery and rendering -------------------------------------------------------


def test_no_legacy_jobs_is_a_noop(env: Env) -> None:
    assert env.migrate().returncode == 0
    assert env.la_files() == []
    untouched(env)


def test_drain_only_replaces_only_drain(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    assert env.la_files() == ["com.plugly-memory.drain.plist"]
    assert env.loaded() == ["com.plugly-memory.drain"]
    assert (env.bak / "com.reflect.drain.plist").exists()
    assert env.link.is_symlink() and env.link.resolve() == env.root.resolve()
    rendered = plistlib.loads((env.la / "com.plugly-memory.drain.plist").read_bytes())
    assert rendered["Label"] == "com.plugly-memory.drain"
    assert rendered["ProgramArguments"][1] == f"{env.link}/hooks/reflect-drain-bg.sh"


def test_path_with_sed_and_xml_metacharacters_renders_exactly(env: Env) -> None:
    env.legacy("drain")
    odd = env.tmp / "home" / "a&b|c\\d<e>"
    assert env.migrate(link=odd).returncode == 0
    rendered = plistlib.loads((env.la / "com.plugly-memory.drain.plist").read_bytes())
    assert rendered["ProgramArguments"][1] == f"{odd}/hooks/reflect-drain-bg.sh"


def test_relative_and_option_like_paths_become_absolute(env: Env) -> None:
    env.legacy("drain")
    r = env.raw("--plugin-root", str(env.root), "--launch-agents", "LaunchAgents",
                "--backup-dir", "-bak", "--plugin-link", "home/rel-link", cwd=env.tmp)
    assert r.returncode == 0, r.stderr
    rendered = plistlib.loads((env.la / "com.plugly-memory.drain.plist").read_bytes())
    assert rendered["ProgramArguments"][1] == f"{env.tmp}/home/rel-link/hooks/reflect-drain-bg.sh"
    assert (env.tmp / "-bak" / "manifest").exists()


def test_auto_discovery_picks_the_newest_version_numerically(env: Env) -> None:
    cache = env.root.parent
    for v in ("6.9.0", "6.10.0"):
        shutil.copytree(env.root, cache / v)
    env.legacy("drain")
    claude = env.tmp / "home" / ".claude" / "plugins"
    claude.mkdir(parents=True)
    os.symlink(env.tmp / "cache", claude / "cache")
    assert env.run().returncode == 0
    assert env.link.resolve() == (cache / "6.10.0").resolve()


# --- preflight refusals leave everything untouched ---------------------------------


def test_lint_failure_leaves_everything_untouched(env: Env) -> None:
    env.legacy("drain")
    env.legacy("maintenance")
    env.flag("fail_lint")
    assert env.migrate().returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist", "com.reflect.maintenance.plist"]
    assert env.loaded() == ["com.reflect.drain", "com.reflect.maintenance"]
    untouched(env)


def test_path_that_breaks_xml_fails_before_touching_anything(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate(link=env.tmp / "home" / "a--b").returncode != 0  # '--' breaks the XML comment
    assert env.la_files() == ["com.reflect.drain.plist"]
    untouched(env)


def test_invalid_plugin_dir_exits_before_touching_anything(env: Env) -> None:
    env.legacy("drain")
    (env.root / "launchd" / "com.plugly-memory.idle.plist").unlink()
    assert env.migrate().returncode != 0
    assert env.run("--plugin-root", str(env.tmp / "nope")).returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"]
    untouched(env)


def test_loaded_legacy_without_plist_aborts(env: Env) -> None:
    env.flag("loaded/com.reflect.forget")
    assert env.migrate().returncode != 0
    assert env.loaded() == ["com.reflect.forget"]
    untouched(env)


def test_failed_disabled_state_query_aborts(env: Env) -> None:
    env.legacy("drain")
    env.flag("fail_print_disabled")
    assert env.migrate().returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"] and env.loaded() == ["com.reflect.drain"]
    untouched(env)


def test_canonical_label_already_loaded_elsewhere_aborts_and_stays_loaded(env: Env) -> None:
    env.legacy("drain")
    env.flag("loaded/com.plugly-memory.drain")  # no plist in LaunchAgents
    assert env.migrate().returncode != 0
    assert env.loaded() == ["com.plugly-memory.drain", "com.reflect.drain"]
    untouched(env)


def test_symlinked_legacy_plist_is_refused(env: Env) -> None:
    env.legacy("drain")
    real = env.tmp / "dotfiles.plist"
    (env.la / "com.reflect.drain.plist").rename(real)
    os.symlink(real, env.la / "com.reflect.drain.plist")
    assert env.migrate().returncode != 0
    assert (env.la / "com.reflect.drain.plist").is_symlink() and real.exists()
    untouched(env)


def test_existing_canonical_plist_or_symlink_is_refused(env: Env) -> None:
    env.legacy("drain")
    os.symlink(env.tmp / "elsewhere", env.la / "com.plugly-memory.drain.plist")  # dangling symlink
    assert env.migrate().returncode != 0
    assert not (env.tmp / "elsewhere").exists()  # never written through
    untouched(env)


def test_refuses_to_replace_a_real_directory_at_the_plugin_link(env: Env) -> None:
    env.legacy("drain")
    env.link.mkdir(parents=True)
    assert env.migrate().returncode != 0
    assert env.mutating_calls() == [] and not env.bak.exists()


# --- locking -----------------------------------------------------------------------


def hold_lock(path: Path) -> subprocess.Popen:
    """Hold the same kernel flock the script uses, from another process."""
    path.parent.mkdir(parents=True, exist_ok=True)
    p = procgroup.spawn(
        ["perl", "-e", 'use Fcntl ":flock"; open($f, ">>", shift); flock($f, LOCK_EX) or die; $|=1; print "held\\n"; sleep 60',
         str(path)], stdout=subprocess.PIPE, text=True)
    assert p.stdout is not None and p.stdout.readline().strip() == "held"
    return p


def test_second_run_is_refused_while_the_kernel_lock_is_held(env: Env) -> None:
    env.legacy("drain")
    holder = hold_lock(env.lockfile)
    try:
        assert env.migrate().returncode != 0
        assert env.rollback().returncode != 0
        # a different --backup-dir does not escape the lock: it is keyed to the user domain
        assert env.run("--plugin-root", str(env.root), "--backup-dir", str(env.tmp / "other")).returncode != 0
        assert env.la_files() == ["com.reflect.drain.plist"] and env.mutating_calls() == []
    finally:
        holder.kill()
        holder.wait()
    assert env.migrate().returncode == 0  # the lock died with its holder: nothing stale to clean up


# --- disabled / stopped state is preserved -----------------------------------------


def test_disabled_legacy_stays_disabled_and_replacement_is_not_loaded(env: Env) -> None:
    env.legacy("drain")
    env.legacy("idle", loaded=False, disabled=True)
    assert env.migrate().returncode == 0
    assert env.la_files() == ["com.plugly-memory.drain.plist", "com.plugly-memory.idle.plist"]
    assert env.loaded() == ["com.plugly-memory.drain"]
    assert "com.reflect.idle" in env.disabled() and "com.plugly-memory.idle" in env.disabled()
    assert not any("idle" in c for c in env.mutating_calls() if c.split()[1] in ("bootstrap", "enable"))


def test_stopped_but_enabled_legacy_is_not_started_by_migrate_or_rollback(env: Env) -> None:
    env.legacy("idle", loaded=False)
    assert env.migrate().returncode == 0
    assert env.la_files() == ["com.plugly-memory.idle.plist"] and env.loaded() == []
    assert env.rollback().returncode == 0
    assert env.la_files() == ["com.reflect.idle.plist"] and env.loaded() == []
    assert not any(c.split()[1] == "bootstrap" for c in env.calls())


# --- failure and recovery ----------------------------------------------------------


def test_bootstrap_failure_restores_the_legacy_job_and_stops(env: Env) -> None:
    for n in ("drain", "idle", "maintenance"):
        env.legacy(n)
    env.flag("fail_bootstrap/com.plugly-memory.idle")
    assert env.migrate().returncode == 1
    # drain migrated, idle restored, maintenance untouched (run stopped at idle).
    assert env.la_files() == [
        "com.plugly-memory.drain.plist", "com.reflect.idle.plist", "com.reflect.maintenance.plist"]
    assert env.loaded() == ["com.plugly-memory.drain", "com.reflect.idle", "com.reflect.maintenance"]
    assert env.manifest().exists()  # earlier label migrated: keep the journal for --rollback


def test_bootstrap_failure_on_first_job_restores_everything_and_clears_the_journal(env: Env) -> None:
    env.legacy("drain")
    before = env.la_bytes()
    env.flag("fail_bootstrap/com.plugly-memory.drain")
    assert env.migrate().returncode == 1
    assert env.la_bytes() == before and env.loaded() == ["com.reflect.drain"]
    assert not env.manifest().exists() and not env.link.exists()
    env.unflag("fail_bootstrap/com.plugly-memory.drain")
    assert env.migrate().returncode == 0  # a retry is not blocked
    assert env.loaded() == ["com.plugly-memory.drain"]


def test_failed_unload_of_the_legacy_job_leaves_its_plist_and_job_alone(env: Env) -> None:
    env.legacy("drain")
    before = env.la_bytes()
    env.flag("fail_bootout/com.reflect.drain")
    assert env.migrate().returncode == 1
    assert env.la_bytes() == before  # plist neither removed nor replaced
    assert env.loaded() == ["com.reflect.drain"]  # replacement never started
    assert not any(c.startswith("launchctl bootstrap") and "plugly-memory" in c for c in env.calls())
    assert not env.link.exists()


def test_failed_recovery_keeps_the_manifest_and_exits_3_then_rollback_heals(env: Env) -> None:
    env.legacy("drain")
    before = env.la_bytes()
    env.flag("fail_bootstrap/com.plugly-memory.drain")
    env.flag("fail_bootstrap/com.reflect.drain")  # the legacy job cannot be restarted either
    r = env.migrate()
    assert r.returncode == 3
    assert env.manifest().exists()
    assert env.la_bytes() == before  # legacy plist back, canonical plist moved out
    assert env.loaded() == []  # honest: nothing is running
    env.unflag("fail_bootstrap/com.plugly-memory.drain")
    env.unflag("fail_bootstrap/com.reflect.drain")
    assert env.rollback().returncode == 0
    assert env.loaded() == ["com.reflect.drain"] and env.la_bytes() == before
    assert (env.bak / "manifest.rolled-back").exists() and not env.link.exists()


# --- rollback ----------------------------------------------------------------------


def test_rollback_round_trip(env: Env) -> None:
    env.legacy("drain")
    env.legacy("idle", loaded=False, disabled=True)
    env.legacy("synthesis")
    before = env.la_bytes()
    assert env.migrate().returncode == 0
    assert "com.plugly-memory.idle.plist" in env.la_files()
    canonical = {n: b for n, b in env.la_bytes().items() if n.startswith("com.plugly-memory.")}

    assert env.rollback().returncode == 0
    assert env.la_bytes() == before
    assert env.loaded() == ["com.reflect.drain", "com.reflect.synthesis"]  # idle stays off
    assert "com.reflect.idle" in env.disabled()
    archived = {p.name.rsplit(".plist", 1)[0]: p.read_bytes() for p in (env.bak / "canonical").iterdir()}
    assert sorted(archived) == [f"com.plugly-memory.{n}" for n in ("drain", "idle", "synthesis")]
    assert all(b == canonical[k + ".plist"] for k, b in archived.items())  # every plist, exact bytes
    assert not any(f.startswith("com.plugly-memory") for f in env.la_files())
    assert not env.manifest().exists() and (env.bak / "manifest.rolled-back").exists()
    assert not env.link.exists()  # it did not exist before the migration


def test_rollback_restores_the_previous_link_and_canonical_override(env: Env) -> None:
    env.legacy("drain")
    old_root = env.tmp / "old-root"
    old_root.mkdir()
    env.link.parent.mkdir(parents=True)
    os.symlink(old_root, env.link)
    env.flag("disabled/com.plugly-memory.drain")  # pre-existing override on the canonical label
    assert env.migrate().returncode == 0
    assert env.link.resolve() == env.root.resolve()
    assert "com.plugly-memory.drain" not in env.disabled()  # enabled so it could bootstrap
    assert env.rollback().returncode == 0
    assert env.link.resolve() == old_root.resolve()
    assert "com.plugly-memory.drain" in env.disabled()  # override restored


def test_rollback_after_partial_failure_restores_the_cut_over_set_and_leaves_the_rest(env: Env) -> None:
    for n in ("drain", "idle", "maintenance"):
        env.legacy(n)
    before = env.la_bytes()
    env.flag("fail_bootstrap/com.plugly-memory.idle")
    assert env.migrate().returncode == 1
    n = len(env.calls())
    assert env.rollback().returncode == 0
    assert env.la_bytes() == before
    assert env.loaded() == ["com.reflect.drain", "com.reflect.idle", "com.reflect.maintenance"]
    assert not any("maintenance" in c for c in env.calls()[n:])  # never cut over: not touched
    assert not any("idle" in c for c in env.calls()[n:])  # restored by recovery and journaled: skipped


def test_rollback_without_manifest_changes_nothing(env: Env) -> None:
    assert env.rollback().returncode != 0
    assert not env.bak.exists() and env.mutating_calls() == []


def test_rollback_refuses_a_backup_that_no_longer_matches_its_digest(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    (env.bak / "com.reflect.drain.plist").write_text("tampered")
    n = len(env.calls())
    assert env.rollback().returncode != 0
    assert not any(c.split()[1] in ("bootout", "bootstrap", "enable", "disable") for c in env.calls()[n:])
    assert env.la_files() == ["com.plugly-memory.drain.plist"] and env.manifest().exists()


def test_rollback_refuses_a_conflicting_live_legacy_file(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    (env.la / "com.reflect.drain.plist").write_text("someone else's file")
    n = len(env.calls())
    assert env.rollback().returncode != 0
    assert (env.la / "com.reflect.drain.plist").read_text() == "someone else's file"
    assert (env.la / "com.plugly-memory.drain.plist").exists()  # canonical not moved out
    assert not any(c.split()[1] in ("bootout", "bootstrap", "enable", "disable") for c in env.calls()[n:])
    assert env.manifest().exists()


def test_rollback_with_a_job_that_will_not_unload_keeps_its_plist_and_the_manifest(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    env.flag("fail_bootout/com.plugly-memory.drain")
    assert env.rollback().returncode == 3
    assert env.la_files() == ["com.plugly-memory.drain.plist"]  # plist not moved while loaded
    assert env.loaded() == ["com.plugly-memory.drain"] and env.manifest().exists()
    env.unflag("fail_bootout/com.plugly-memory.drain")
    assert env.rollback().returncode == 0  # fixable, then idempotent
    assert env.la_files() == ["com.reflect.drain.plist"] and env.loaded() == ["com.reflect.drain"]


def test_rerun_after_migration_is_blocked_until_rollback(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    before, n = env.la_bytes(), len(env.calls())
    assert env.migrate().returncode != 0
    assert env.la_bytes() == before
    assert not any(c.split()[1] in ("bootout", "bootstrap") for c in env.calls()[n:])


def test_script_is_executable_and_bash32_safe() -> None:
    assert os.access(SCRIPT, os.X_OK)
    text = SCRIPT.read_text()
    for banned in ("declare -A", "mapfile", "readarray", "${!", "sort -V", "&>>", "flock -"):
        assert banned not in text, banned


# --- round 4: manifest integrity, domain, hashing, query failures, overrides ---------


def test_tab_in_a_path_is_refused_before_anything_happens(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate(link=env.tmp / "home" / "a\tb").returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"]
    untouched(env)


def test_rollback_refuses_a_manifest_with_shifted_or_unknown_fields(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    good = env.manifest().read_text()
    n = len(env.calls())
    for bad in (
        good.replace("\tpending\t", "\tbogus\t").replace("\tdone\t", "\tbogus\t"),
        good.replace("L\t", "L\tX\t", 1),  # field shift
        good + "Z\textra\n",
        good.replace("V\t2", "V\t9"),
    ):
        env.manifest().write_text(bad)
        r = env.rollback()
        assert r.returncode == 3, bad
        assert env.manifest().read_text() == bad  # kept untouched
        assert env.la_files() == ["com.plugly-memory.drain.plist"]
    assert not any(c.split()[1] in ("bootout", "bootstrap", "enable", "disable") for c in env.calls()[n:])


def test_rollback_with_an_old_format_manifest_keeps_it_and_changes_nothing(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    env.manifest().write_text("drain active\n")  # what the first version of the script wrote
    n = len(env.calls())
    assert env.rollback().returncode == 3
    assert env.manifest().read_text() == "drain active\n"
    assert env.la_files() == ["com.plugly-memory.drain.plist"]
    assert not any(c.split()[1] in ("bootout", "bootstrap", "enable", "disable") for c in env.calls()[n:])


def test_backup_dir_may_not_alias_launch_agents(env: Env) -> None:
    env.legacy("drain")
    before = env.la_bytes()
    alias = env.tmp / "alias"
    os.symlink(env.la, alias)
    inside = env.la / "backup"
    for bak in (env.la, alias, inside):
        r = env.run("--plugin-root", str(env.root), "--backup-dir", str(bak))
        assert r.returncode != 0, bak
        assert env.la_bytes() == before  # nothing written, nothing removed (no backup dir inside it either)
    assert env.mutating_calls() == []


def test_rollback_with_another_uid_is_refused(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    n = len(env.calls())
    assert env.run("--rollback", "--uid", "502").returncode != 0
    assert env.manifest().exists() and env.la_files() == ["com.plugly-memory.drain.plist"]
    assert not any(c.split()[1] in ("bootout", "bootstrap", "enable", "disable") for c in env.calls()[n:])


def test_hash_failure_aborts_migration_before_any_change(env: Env) -> None:
    env.legacy("drain")
    env.flag("fail_hash")
    assert env.migrate().returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"] and env.loaded() == ["com.reflect.drain"]
    assert env.mutating_calls() == [] and not env.manifest().exists()


def test_hash_failure_cannot_pass_rollback_verification(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    env.flag("fail_hash")
    n = len(env.calls())
    assert env.rollback().returncode != 0
    assert env.la_files() == ["com.plugly-memory.drain.plist"] and env.manifest().exists()
    assert not any(c.split()[1] in ("bootout", "bootstrap", "enable", "disable") for c in env.calls()[n:])


def test_a_failed_launchctl_print_is_not_read_as_unloaded(env: Env) -> None:
    env.legacy("drain")
    env.flag("fail_print/com.reflect.drain")
    assert env.migrate().returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"]
    untouched(env)
    env.unflag("fail_print/com.reflect.drain")
    env.flag("fail_print/com.plugly-memory.drain")  # canonical state unknown: also refused
    assert env.migrate().returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"] and env.mutating_calls() == []


def test_plain_migration_and_rollback_never_write_overrides_that_did_not_exist(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0 and env.rollback().returncode == 0
    assert not any(c.split()[1] in ("enable", "disable") for c in env.calls())  # unset stays unset


def test_stopped_enabled_legacy_with_a_disabled_canonical_label_gets_an_enabled_replacement(env: Env) -> None:
    env.legacy("idle", loaded=False)
    env.flag("disabled/com.plugly-memory.idle")
    assert env.migrate().returncode == 0
    assert "com.plugly-memory.idle" not in env.disabled()  # mirrors the enabled legacy job
    assert env.loaded() == []  # but it was stopped, so it is not started
    assert env.rollback().returncode == 0
    assert "com.plugly-memory.idle" in env.disabled()  # snapshot restored


def test_explicitly_enabled_canonical_override_is_restored_as_enabled(env: Env) -> None:
    env.legacy("drain")
    env.flag("enabled/com.plugly-memory.drain")
    env.flag("disabled/com.reflect.drain")  # legacy disabled: replacement must end up disabled
    assert env.migrate().returncode == 0
    assert "com.plugly-memory.drain" in env.disabled()
    assert env.rollback().returncode == 0
    assert "com.plugly-memory.drain" not in env.disabled()
    assert "com.reflect.drain" in env.disabled()


def test_a_restored_label_is_not_touched_again_by_a_retried_rollback(env: Env) -> None:
    env.legacy("drain")
    env.legacy("idle")
    assert env.migrate().returncode == 0
    env.flag("fail_bootout/com.plugly-memory.idle")
    assert env.rollback().returncode == 3  # drain restored, idle stuck
    assert env.loaded() == ["com.plugly-memory.idle", "com.reflect.drain"]
    env.unflag("fail_bootout/com.plugly-memory.idle")
    n = len(env.calls())
    assert env.rollback().returncode == 0
    assert not any("drain" in c for c in env.calls()[n:])  # skipped: already restored
    assert env.loaded() == ["com.reflect.drain", "com.reflect.idle"]


def test_rollback_refuses_symlinked_backup_or_canonical_directories(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    n = len(env.calls())
    elsewhere = env.tmp / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, env.bak / "canonical")
    assert env.rollback().returncode != 0
    assert list(elsewhere.iterdir()) == [] and env.la_files() == ["com.plugly-memory.drain.plist"]
    (env.bak / "canonical").unlink()
    real = env.tmp / "bak.real"
    env.bak.rename(real)
    os.symlink(real, env.bak)
    assert env.rollback().returncode != 0
    assert list(elsewhere.iterdir()) == [] and env.la_files() == ["com.plugly-memory.drain.plist"]
    assert not any(c.split()[1] in ("bootout", "bootstrap", "enable", "disable") for c in env.calls()[n:])


def test_rollback_does_not_clobber_a_link_someone_else_repointed(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    mine = env.tmp / "someone-elses-root"
    mine.mkdir()
    env.link.unlink()
    os.symlink(mine, env.link)
    assert env.rollback().returncode == 0
    assert env.link.resolve() == mine.resolve()


def test_a_hash_tool_that_succeeds_with_no_digest_is_not_trusted(env: Env) -> None:
    env.legacy("drain")
    env.flag("garbage_hash")
    assert env.migrate().returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"] and env.loaded() == ["com.reflect.drain"]
    assert env.mutating_calls() == [] and not env.manifest().exists()


def test_failed_unload_followed_by_a_failed_query_does_not_count_as_unloaded(env: Env) -> None:
    env.legacy("drain")
    before = env.la_bytes()
    env.flag("fail_bootout/com.reflect.drain")
    env.flag("print_breaks_after_failed_bootout")
    r = env.migrate()
    assert r.returncode == 3  # recovery cannot verify the legacy job: manifest kept, loud failure
    assert env.la_bytes() == before  # its plist was never removed, no replacement installed
    assert env.manifest().exists()
    assert not any(c.startswith("launchctl bootstrap") for c in env.calls())
