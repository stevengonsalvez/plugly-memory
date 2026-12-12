"""Existing `reflect@<marketplace>` installs must keep resolving after the rename."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_marketplace_lists_the_legacy_entry_next_to_the_canonical_one():
    plugins = {p["name"]: p for p in json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())["plugins"]}
    assert set(plugins) == {"plugly-memory", "reflect"}
    assert plugins["reflect"]["source"] == plugins["plugly-memory"]["source"]


@pytest.mark.skipif(shutil.which("claude") is None, reason="needs the Claude CLI")
@pytest.mark.parametrize("plugin", ["reflect", "plugly-memory"])
def test_both_identities_install_from_the_marketplace_with_the_real_cli(tmp_path, plugin):
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude")}
    marketplace = tmp_path / "mk"
    shutil.copytree(ROOT / ".claude-plugin", marketplace / ".claude-plugin")
    shutil.copytree(ROOT / "plugin", marketplace / "plugin", ignore=shutil.ignore_patterns("__pycache__", ".git"))
    name = json.loads((marketplace / ".claude-plugin/marketplace.json").read_text())["name"]

    def run(*args):
        return subprocess.run(["claude", "plugin", *args], env=env, capture_output=True, text=True, timeout=120)

    assert run("marketplace", "add", str(marketplace)).returncode == 0
    assert run("install", f"{plugin}@{name}").returncode == 0
    listing = json.loads(run("list", "--json").stdout)
    assert any(p["id"] == f"{plugin}@{name}" and p["enabled"] for p in listing)
