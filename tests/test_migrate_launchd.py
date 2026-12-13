"""Tests for plugin/launchd/migrate-launchd.sh.

Runs on Linux CI: `launchctl` and `plutil` are PATH shims. The launchctl shim keeps
loaded/disabled state as files and logs every call; the plutil shim lints with a real
XML parser, so a render that produces broken XML fails exactly as `plutil -lint` would.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "plugin" / "launchd" / "migrate-launchd.sh"
TEMPLATES = REPO / "plugin" / "launchd"
NAMES = ["drain", "forget", "idle", "maintenance", "synthesis"]

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("awk") is None,
    reason="needs bash and awk",
)

LAUNCHCTL = r"""#!/usr/bin/env bash
S="$STUB_STATE"; mkdir -p "$S/loaded" "$S/disabled"
echo "launchctl $*" >> "$S/log"
label_of() { grep -A1 '<key>Label</key>' "$1" | sed -n 's|.*<string>\(.*\)</string>.*|\1|p' | head -1; }
case "$1" in
  print) [ -e "$S/loaded/${2##*/}" ] ;;
  print-disabled)
    echo "disabled services = {"
    for f in "$S/disabled"/*; do [ -e "$f" ] && echo "    \"$(basename "$f")\" => disabled"; done
    echo "}" ;;
  bootout) rm -f "$S/loaded/${2##*/}" ;;
  bootstrap)
    l=$(label_of "$3")
    [ -e "$S/fail_bootstrap/$l" ] && { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }
    [ -e "$S/disabled/$l" ] && { echo "service is disabled" >&2; exit 5; }
    touch "$S/loaded/$l" ;;
  enable) rm -f "$S/disabled/${2##*/}" ;;
  disable) touch "$S/disabled/${2##*/}" ;;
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
        self.shim = shim

    def legacy(self, name: str, *, loaded: bool = True, disabled: bool = False) -> None:
        label = f"com.reflect.{name}"
        shutil.copy(TEMPLATES / f"{label}.plist", self.la / f"{label}.plist")
        (self.state / "loaded").mkdir(exist_ok=True)
        (self.state / "disabled").mkdir(exist_ok=True)
        if loaded:
            (self.state / "loaded" / label).touch()
        if disabled:
            (self.state / "disabled" / label).touch()

    def flag(self, rel: str) -> None:
        p = self.state / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()

    def run(self, *args: str, link: Path | None = None) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "PATH": f"{self.shim}{os.pathsep}{os.environ['PATH']}",
            "STUB_STATE": str(self.state),
            "HOME": str(self.tmp / "home"),
            "TMPDIR": str(self.tmp),
        }
        cmd = ["bash", str(SCRIPT), "--launch-agents", str(self.la), "--backup-dir", str(self.bak),
               "--uid", "501", "--plugin-link", str(link or self.link), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)

    def migrate(self, **kw) -> subprocess.CompletedProcess:
        return self.run("--plugin-root", str(self.root), **kw)

    def la_files(self) -> list[str]:
        return sorted(p.name for p in self.la.iterdir())

    def loaded(self) -> list[str]:
        return sorted(p.name for p in (self.state / "loaded").iterdir())

    def disabled(self) -> list[str]:
        return sorted(p.name for p in (self.state / "disabled").iterdir())

    def calls(self) -> list[str]:
        log = self.state / "log"
        return log.read_text().splitlines() if log.exists() else []

    def mutating_calls(self) -> list[str]:
        return [c for c in self.calls() if c.split()[1] in ("bootout", "bootstrap", "enable", "disable")]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_no_legacy_jobs_is_a_noop(env: Env) -> None:
    r = env.migrate()
    assert r.returncode == 0, r.stderr
    assert "nothing to do" in r.stdout
    assert env.la_files() == []
    assert not env.link.exists() and not env.bak.exists()
    assert env.mutating_calls() == []


def test_drain_only_replaces_only_drain(env: Env) -> None:
    env.legacy("drain")
    r = env.migrate()
    assert r.returncode == 0, r.stderr
    assert env.la_files() == ["com.plugly-memory.drain.plist"]
    assert env.loaded() == ["com.plugly-memory.drain"]
    assert (env.bak / "com.reflect.drain.plist").exists()
    assert env.link.is_symlink() and env.link.resolve() == env.root.resolve()
    rendered = plistlib.loads((env.la / "com.plugly-memory.drain.plist").read_bytes())
    assert rendered["Label"] == "com.plugly-memory.drain"
    assert rendered["ProgramArguments"][1] == f"{env.link}/hooks/reflect-drain-bg.sh"
    assert "{{" not in (env.la / "com.plugly-memory.drain.plist").read_text()


def test_disabled_legacy_stays_disabled_and_replacement_is_not_loaded(env: Env) -> None:
    env.legacy("drain")
    env.legacy("idle", loaded=False, disabled=True)
    r = env.migrate()
    assert r.returncode == 0, r.stderr
    assert env.la_files() == ["com.plugly-memory.drain.plist", "com.plugly-memory.idle.plist"]
    assert env.loaded() == ["com.plugly-memory.drain"]
    assert "com.reflect.idle" in env.disabled()  # never re-enabled
    assert "com.plugly-memory.idle" in env.disabled()
    assert not any("bootstrap" in c and "idle" in c for c in env.calls())
    assert not any(c.startswith("launchctl enable") and "idle" in c for c in env.calls())


def test_lint_failure_leaves_everything_untouched(env: Env) -> None:
    env.legacy("drain")
    env.legacy("maintenance")
    env.flag("fail_lint")
    r = env.migrate()
    assert r.returncode != 0 and "nothing changed" in r.stderr
    assert env.la_files() == ["com.reflect.drain.plist", "com.reflect.maintenance.plist"]
    assert env.loaded() == ["com.reflect.drain", "com.reflect.maintenance"]
    assert env.mutating_calls() == []
    assert not env.bak.exists() and not env.link.exists()


def test_path_that_breaks_xml_fails_before_touching_anything(env: Env) -> None:
    env.legacy("drain")
    bad = env.tmp / "home" / "a--b"  # '--' is illegal inside the XML comment header
    r = env.migrate(link=bad)
    assert r.returncode != 0 and "nothing changed" in r.stderr
    assert env.la_files() == ["com.reflect.drain.plist"]
    assert env.mutating_calls() == [] and not env.bak.exists()


def test_path_with_sed_and_xml_metacharacters_renders_exactly(env: Env) -> None:
    env.legacy("drain")
    odd = env.tmp / "home" / "a&b|c\\d<e>"
    r = env.migrate(link=odd)
    assert r.returncode == 0, r.stderr
    rendered = plistlib.loads((env.la / "com.plugly-memory.drain.plist").read_bytes())
    assert rendered["ProgramArguments"][1] == f"{odd}/hooks/reflect-drain-bg.sh"


def test_invalid_plugin_dir_exits_before_touching_anything(env: Env) -> None:
    env.legacy("drain")
    (env.root / "launchd" / "com.plugly-memory.idle.plist").unlink()
    r = env.migrate()
    assert r.returncode != 0 and "missing launchd/com.plugly-memory.idle.plist" in r.stderr
    r = env.run("--plugin-root", str(env.tmp / "nope"))
    assert r.returncode != 0
    assert env.la_files() == ["com.reflect.drain.plist"] and env.mutating_calls() == []


def test_loaded_legacy_without_plist_aborts(env: Env) -> None:
    env.flag("loaded/com.reflect.forget")
    r = env.migrate()
    assert r.returncode != 0 and "cannot be restored" in r.stderr
    assert env.mutating_calls() == [] and env.loaded() == ["com.reflect.forget"]


def test_bootstrap_failure_restores_the_legacy_job_and_stops(env: Env) -> None:
    for n in ("drain", "idle", "maintenance"):
        env.legacy(n)
    env.flag("fail_bootstrap/com.plugly-memory.idle")
    r = env.migrate()
    assert r.returncode == 1
    assert "cutover of idle failed" in r.stderr and "--rollback" in r.stderr
    # drain migrated, idle restored, maintenance untouched (run stopped at idle).
    assert env.la_files() == [
        "com.plugly-memory.drain.plist", "com.reflect.idle.plist", "com.reflect.maintenance.plist"]
    assert env.loaded() == ["com.plugly-memory.drain", "com.reflect.idle", "com.reflect.maintenance"]


def test_bootstrap_failure_on_first_job_leaves_no_manifest(env: Env) -> None:
    env.legacy("drain")
    env.flag("fail_bootstrap/com.plugly-memory.drain")
    r = env.migrate()
    assert r.returncode == 1
    assert env.la_files() == ["com.reflect.drain.plist"] and env.loaded() == ["com.reflect.drain"]
    assert not (env.bak / "manifest").exists()
    assert "previous migration manifest" not in env.migrate().stderr  # no stale manifest


def test_rollback_round_trip(env: Env) -> None:
    env.legacy("drain")
    env.legacy("idle", loaded=False, disabled=True)
    env.legacy("synthesis")
    before = {p.name: p.read_bytes() for p in env.la.iterdir()}
    assert env.migrate().returncode == 0
    assert "com.plugly-memory.idle.plist" in env.la_files()

    r = env.run("--rollback")
    assert r.returncode == 0, r.stderr
    assert {p.name: p.read_bytes() for p in env.la.iterdir()} == before
    assert env.loaded() == ["com.reflect.drain", "com.reflect.synthesis"]  # idle stays off
    assert "com.reflect.idle" in env.disabled()
    assert sorted(p.name for p in (env.bak / "canonical").iterdir()) == [
        f"com.plugly-memory.{n}.plist" for n in ("drain", "idle", "synthesis")]
    assert not (env.bak / "manifest").exists()
    assert (env.bak / "manifest.rolled-back").exists()
    # canonical jobs are not left in LaunchAgents, so they cannot reload at login
    assert not any(f.startswith("com.plugly-memory") for f in env.la_files())


def test_rollback_after_partial_failure_restores_the_whole_set(env: Env) -> None:
    for n in ("drain", "idle"):
        env.legacy(n)
    before = {p.name: p.read_bytes() for p in env.la.iterdir()}
    env.flag("fail_bootstrap/com.plugly-memory.idle")
    assert env.migrate().returncode == 1
    assert env.run("--rollback").returncode == 0
    assert {p.name: p.read_bytes() for p in env.la.iterdir()} == before
    assert env.loaded() == ["com.reflect.drain", "com.reflect.idle"]


def test_rollback_without_manifest_fails_cleanly(env: Env) -> None:
    r = env.run("--rollback")
    assert r.returncode != 0 and "nothing to roll back" in r.stderr


def test_rerun_after_migration_is_blocked_until_rollback(env: Env) -> None:
    env.legacy("drain")
    assert env.migrate().returncode == 0
    r = env.migrate()
    assert r.returncode != 0 and "--rollback" in r.stderr


def test_refuses_to_replace_a_real_directory_at_the_plugin_link(env: Env) -> None:
    env.legacy("drain")
    env.link.mkdir(parents=True)
    r = env.migrate()
    assert r.returncode != 0 and "not a symlink" in r.stderr
    assert env.mutating_calls() == []


def test_auto_discovery_picks_the_newest_version_numerically(env: Env, tmp_path: Path) -> None:
    cache = env.root.parent
    for v in ("6.9.0", "6.10.0"):
        shutil.copytree(env.root, cache / v)
    env.legacy("drain")
    home = tmp_path / "home"
    (home / ".claude" / "plugins").mkdir(parents=True)
    os.symlink(env.tmp / "cache", home / ".claude" / "plugins" / "cache")
    r = env.run()
    assert r.returncode == 0, r.stderr
    assert env.link.resolve() == (cache / "6.10.0").resolve()


def test_script_is_executable_and_bash32_safe() -> None:
    assert os.access(SCRIPT, os.X_OK)
    text = SCRIPT.read_text()
    for banned in ("declare -A", "mapfile", "readarray", "${!", "sort -V", "&>>"):
        assert banned not in textwrap.dedent(text), banned
