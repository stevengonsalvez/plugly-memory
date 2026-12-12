"""`reflect timeline --explain` runs the helper of an active plugin install, nothing else."""
from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from reflect_kb.cli.learnings_cli import cli

CANONICAL = "plugly-memory/plugly-memory/6.0.0"
LEGACY = "ainb-reflect-memory/reflect/5.9.0"


def _helper(root, marker):
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    helper = scripts / "reflect_timeline.sh"
    helper.write_text(f'#!/bin/sh\necho "$0|$@" >> "{marker}"\n')
    helper.chmod(0o755)
    return helper


def _cache(home, relative):
    return home / ".claude/plugins/cache" / relative


def _register(home, plugin_id, install_path):
    settings = home / ".claude/settings.json"
    enabled = json.loads(settings.read_text()).get("enabledPlugins", {}) if settings.exists() else {}
    enabled[plugin_id] = True
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"enabledPlugins": enabled}))
    registry = home / ".claude/plugins/installed_plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(registry.read_text()) if registry.exists() else {"version": 2, "plugins": {}}
    data["plugins"].setdefault(plugin_id, []).append({"scope": "user", "installPath": str(install_path)})
    registry.write_text(json.dumps(data))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    marker = tmp_path / "ran.log"
    return tmp_path, marker


def _explain():
    return CliRunner().invoke(cli, ["timeline", "--explain", "REC"])


@pytest.mark.parametrize("relative", [CANONICAL, LEGACY])
def test_runs_the_active_registered_helper_with_its_arguments(env, relative):
    home, marker = env
    root = _cache(home, relative)
    helper = _helper(root, marker)
    plugin_id = "plugly-memory@plugly-memory" if "plugly" in relative else "reflect@ainb-reflect-memory"
    _register(home, plugin_id, root)
    assert _explain().exit_code == 0
    assert marker.read_text().strip() == f"{helper}|--explain REC"


def test_prefers_the_registered_install_over_a_newer_stale_cache(env):
    home, marker = env
    stale = _helper(_cache(home, "plugly-memory/plugly-memory/5.0.0"), marker)
    active = _helper(_cache(home, CANONICAL), marker)
    stale.touch()                                  # newest mtime, but not the registered install
    _register(home, "plugly-memory@plugly-memory", _cache(home, CANONICAL))
    assert _explain().exit_code == 0
    assert marker.read_text().strip().startswith(str(active))


def test_a_different_cached_plugin_with_the_same_filename_is_never_executed(env):
    home, marker = env
    _helper(_cache(home, "other-marketplace/some-other-plugin/1.0.0"), marker)
    _register(home, "some-other-plugin@other-marketplace", _cache(home, "other-marketplace/some-other-plugin/1.0.0"))
    result = _explain()
    assert result.exit_code != 0
    assert not marker.exists()


def test_without_a_registry_only_identity_named_cache_dirs_are_searched(env):
    home, marker = env
    _helper(_cache(home, "other-marketplace/some-other-plugin/9.9.9"), marker)
    legacy = _helper(_cache(home, "agents-in-a-box/reflect/5.0.0"), marker)   # another marketplace, legacy plugin name
    assert _explain().exit_code == 0
    assert marker.read_text().strip().startswith(str(legacy))


def test_a_disabled_registered_install_is_not_executed(env):
    home, marker = env
    root = _cache(home, CANONICAL)
    _helper(root, marker)
    _register(home, "plugly-memory@plugly-memory", root)
    (home / ".claude/settings.json").write_text(json.dumps({"enabledPlugins": {"plugly-memory@plugly-memory": False}}))
    assert _explain().exit_code != 0
    assert not marker.exists()


def test_claude_plugin_root_is_trusted_only_when_it_is_a_registered_install(env, monkeypatch):
    home, marker = env
    registered = _cache(home, CANONICAL)
    _helper(registered, marker)
    _register(home, "plugly-memory@plugly-memory", registered)
    rogue = home / "rogue"
    _helper(rogue, marker)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(rogue))
    assert _explain().exit_code == 0
    assert marker.read_text().strip().startswith(str(registered / "scripts"))      # not the rogue root
    marker.unlink()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(registered))
    assert _explain().exit_code == 0
    assert marker.read_text().strip().startswith(str(registered / "scripts"))
