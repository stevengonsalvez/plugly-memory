"""`reflect timeline --explain` must find the helper in every plugin cache layout."""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from reflect_kb.cli.learnings_cli import cli

CACHE_LAYOUTS = [
    "plugly-reflect-memory/plugly-reflect-memory/6.0.0/plugin/scripts",  # canonical
    "plugly-reflect-memory/plugly-reflect-memory/6.0.0/scripts",
    "ainb-reflect-memory/reflect/5.9.0/plugin/scripts",  # legacy upgrade
    "ainb-reflect-memory/reflect/5.9.0/scripts",
]


@pytest.mark.parametrize("layout", CACHE_LAYOUTS)
def test_explain_finds_helper_in_plugin_cache(tmp_path, monkeypatch, layout):
    helper_dir = tmp_path / ".claude/plugins/cache" / layout
    helper_dir.mkdir(parents=True)
    helper = helper_dir / "reflect_timeline.sh"
    helper.write_text("#!/bin/sh\necho helper-ran \"$@\"\n")
    helper.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    # The command shells out with subprocess.call, so output bypasses click's capture.
    result = CliRunner().invoke(cli, ["timeline", "--explain", "REC"])
    assert result.exit_code == 0, result.output
