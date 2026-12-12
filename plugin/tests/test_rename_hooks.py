"""Canonical identity works through real lifecycle entrypoints."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "scripts"))
import reflect_gate


@pytest.mark.parametrize("name", ["reflect", "plugly-memory"])
def test_both_skill_identities_suppress_recursive_capture(tmp_path, name):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"message": {
        "role": "user", "content": f"<command-name>{name}</command-name>\nNo, never use var here."
    }}) + "\n")
    assert reflect_gate.evaluate(transcript).reason == "reflect-on-reflect"


@pytest.mark.parametrize("hook", ["reflect-drain-bg.sh", "idle_reflect.sh", "reflect-maintenance-watch.sh"])
def test_canonical_kill_switch_precedes_legacy(tmp_path, hook):
    state = tmp_path / "state"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("REFLECT_", "PLUGLY_MEMORY_"))}
    env.update(HOME=str(tmp_path), REFLECT_DISABLED="0",
               PLUGLY_MEMORY_DISABLED="1", PLUGLY_MEMORY_STATE_DIR=str(state))
    result = subprocess.run(["bash", str(PLUGIN / "hooks" / hook)], env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert not state.exists()


def test_canonical_state_overrides_legacy_for_python_producer(tmp_path):
    state = tmp_path / "canonical"
    old = tmp_path / "old"
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"message": {"role": "user", "content": "No, never use var here. The root cause was a missing index."}}) + "\n")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("REFLECT_", "PLUGLY_MEMORY_"))}
    env.update(HOME=str(tmp_path), REFLECT_STATE_DIR=str(old),
               PLUGLY_MEMORY_STATE_DIR=str(state), PLUGLY_MEMORY_AUTO_REFLECT="1")
    result = subprocess.run([sys.executable, str(PLUGIN / "hooks" / "stop_reflect.py")],
        input=json.dumps({"session_id": "rename-proof", "transcript_path": str(transcript), "cwd": str(tmp_path)}),
        env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    queue = state / "pending_reflections.jsonl"
    assert len(queue.read_text().splitlines()) == 1
    assert not old.exists()


def test_legacy_skill_alias_resolves_sibling_under_both_plugin_roots():
    alias = (PLUGIN / "skills" / "reflect" / "SKILL.md").read_text()
    assert "../plugly-memory/SKILL.md" in alias
    assert "${CLAUDE_PLUGIN_ROOT}/plugin" not in alias
    for root in (PLUGIN, PLUGIN.parent):
        skill_root = root / "skills" if (root / "skills").is_dir() else root / "plugin" / "skills"
        assert (skill_root / "reflect" / ".." / "plugly-memory" / "SKILL.md").is_file()


def test_git_wrapper_refreshes_owned_paths_without_rechaining(tmp_path):
    import shutil

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    hooks = repo / ".git" / "hooks"
    original = "#!/bin/sh\nexit 0\n"
    (hooks / "post-commit").write_text(original)
    (hooks / "post-commit").chmod(0o755)
    for label in ("old-plugin", "new-plugin"):
        source = tmp_path / label / "hooks"
        source.mkdir(parents=True)
        shutil.copy2(PLUGIN / "hooks" / "install_post_commit.sh", source)
        (source / "post_commit.sh").write_text("#!/bin/sh\nexit 0\n")
        subprocess.run(["bash", str(source / "install_post_commit.sh"), str(repo)],
                       check=True, capture_output=True, text=True)
    wrapper = (hooks / "post-commit").read_text()
    assert str(tmp_path / "new-plugin" / "hooks" / "post_commit.sh") in wrapper
    assert str(tmp_path / "old-plugin") not in wrapper
    assert (hooks / "post-commit.reflect-chained").read_text() == original
    assert "PLUGLY_MEMORY_SCRIPTS_DIR=" in wrapper


def test_drain_finds_legacy_cli_installed_off_path(tmp_path):
    """An upgrader with only ~/.local/bin/reflect (not on PATH) must reach it for a real drain call."""
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    calls = tmp_path / "calls.log"
    legacy = bin_dir / "reflect"
    legacy.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 0\n')
    legacy.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    # A queued entry whose transcript is gone makes the drain raise a warning through the CLI.
    (state / "pending_reflections.jsonl").write_text(json.dumps(
        {"session_id": "s1", "transcript_path": str(tmp_path / "missing.jsonl"), "trigger": "stop"}) + "\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "REFLECT_STATE_DIR": str(state),
           "REFLECT_DRAIN_DEBOUNCE_SEC": "0", "REFLECT_QUIET_INSTALL_WARNING": "0"}
    result = subprocess.run(["bash", str(PLUGIN / "hooks" / "reflect-drain-bg.sh")], env=env,
                            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    assert "CLI not found" not in result.stderr
    # The stub recorded a real call, with the subcommand and event the drain raised.
    import time
    for _ in range(50):
        if calls.exists():
            break
        time.sleep(0.2)
    recorded = calls.read_text() if calls.exists() else ""
    assert "errors append" in recorded and "drain_stale" in recorded, recorded


def _codex_copy(home, name):
    import shutil

    target = home / ".codex" / "skills" / name
    shutil.copytree(PLUGIN / "hooks", target / "hooks")
    shutil.copytree(PLUGIN / "scripts", target / "scripts")
    return target / "hooks" / "reflect-drain-bg.sh"


def _fake_drain(root, marker, layout):
    script = root / layout / "reflect-drain-bg.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(f'#!/bin/sh\necho "delegated:$0" >> "{marker}"\nexit 0\n')
    script.chmod(0o755)
    return script


@pytest.mark.parametrize("codex_name", ["plugly-memory", "reflect"])
@pytest.mark.parametrize("cache_path,layout", [
    ("plugly-memory/plugly-memory/6.0.0", "hooks"),
    ("ainb-reflect-memory/reflect/5.9.0", "plugin/hooks"),
    ("agents-in-a-box/reflect/5.9.0", "hooks"),
])
def test_codex_drain_delegates_to_a_newer_active_install_of_either_identity(tmp_path, codex_name, cache_path, layout):
    marker = tmp_path / "marker.log"
    codex = _codex_copy(tmp_path, codex_name)
    install = tmp_path / ".claude/plugins/cache" / cache_path
    fake = _fake_drain(install, marker, layout)
    old = codex.stat().st_mtime - 100
    os.utime(codex, (old, old))
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "REFLECT_STATE_DIR": str(tmp_path / "state")}
    result = subprocess.run(["bash", str(codex)], env=env, capture_output=True, text=True, timeout=30,
                            stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    assert marker.read_text().strip() == f"delegated:{fake}"


def test_codex_drain_never_delegates_to_another_plugins_script(tmp_path):
    marker = tmp_path / "marker.log"
    codex = _codex_copy(tmp_path, "plugly-memory")
    _fake_drain(tmp_path / ".claude/plugins/cache/other-marketplace/some-other-plugin/1.0.0", marker, "hooks")
    old = codex.stat().st_mtime - 100
    os.utime(codex, (old, old))
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "REFLECT_STATE_DIR": str(tmp_path / "state"),
           "REFLECT_QUIET_INSTALL_WARNING": "1"}
    subprocess.run(["bash", str(codex)], env=env, capture_output=True, text=True, timeout=30,
                   stdin=subprocess.DEVNULL)
    assert not marker.exists()


def test_git_wrapper_refresh_leaves_it_readable_and_executable_for_everyone(tmp_path):
    import shutil
    import stat

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    source = tmp_path / "plugin" / "hooks"
    source.mkdir(parents=True)
    shutil.copy2(PLUGIN / "hooks" / "install_post_commit.sh", source)
    (source / "post_commit.sh").write_text("#!/bin/sh\nexit 0\n")
    install = ["bash", str(source / "install_post_commit.sh"), str(repo)]
    old_umask = os.umask(0o077)               # a restrictive umask must not leak into the shared wrapper
    try:
        subprocess.run(install, check=True, capture_output=True, text=True)
        subprocess.run(install, check=True, capture_output=True, text=True)
    finally:
        os.umask(old_umask)
    mode = stat.S_IMODE((repo / ".git" / "hooks" / "post-commit").stat().st_mode)
    assert mode == 0o755, oct(mode)


def test_registered_install_wins_over_a_newer_stale_cache_for_codex_delegation(tmp_path):
    marker = tmp_path / "marker.log"
    codex = _codex_copy(tmp_path, "plugly-memory")
    registered = tmp_path / ".claude/plugins/cache/plugly-memory/plugly-memory/6.0.0"
    stale = tmp_path / ".claude/plugins/cache/plugly-memory/plugly-memory/5.0.0"
    good = _fake_drain(registered, marker, "hooks")
    _fake_drain(stale, marker, "hooks")
    base = codex.stat().st_mtime
    os.utime(codex, (base - 200, base - 200))
    os.utime(good, (base - 100, base - 100))
    os.utime(stale.joinpath("hooks/reflect-drain-bg.sh"), (base + 100, base + 100))   # newest, not registered
    settings = tmp_path / ".claude" / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {"plugly-memory@plugly-memory": True}}))
    (tmp_path / ".claude/plugins/installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"plugly-memory@plugly-memory": [{"scope": "user", "installPath": str(registered)}]}}))
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "REFLECT_STATE_DIR": str(tmp_path / "state")}
    result = subprocess.run(["bash", str(codex)], env=env, capture_output=True, text=True, timeout=30,
                            stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    assert marker.read_text().strip() == f"delegated:{good}"
