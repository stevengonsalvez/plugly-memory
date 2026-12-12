"""Environment compatibility across installed engine and standalone plugin."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from reflect_kb import errors, identity

ROOT = Path(__file__).resolve().parents[1]
STANDALONE = ROOT / "plugin/scripts/identity_env.py"


@pytest.fixture(params=[identity, "standalone"])
def resolver(request):
    if request.param != "standalone":
        return request.param
    spec = importlib.util.spec_from_file_location("standalone_identity", STANDALONE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_current_environment_precedence_and_removal(resolver, monkeypatch):
    monkeypatch.setenv("REFLECT_STATE_DIR", "/legacy")
    monkeypatch.setenv("PLUGLY_MEMORY_STATE_DIR", "/canonical")
    assert resolver.getenv("REFLECT_STATE_DIR") == "/canonical"
    monkeypatch.setenv("PLUGLY_MEMORY_STATE_DIR", "")
    assert resolver.getenv("REFLECT_STATE_DIR", "/fallback") == ""
    monkeypatch.delenv("PLUGLY_MEMORY_STATE_DIR")
    assert resolver.getenv("REFLECT_STATE_DIR") == "/legacy"
    monkeypatch.delenv("REFLECT_STATE_DIR")
    assert resolver.getenv("REFLECT_STATE_DIR", "/fallback") == "/fallback"


def test_subprocess_aliases_are_pure_and_preserve_empty_override(resolver):
    original = {
        "REFLECT_STATE_DIR": "/legacy",
        "PLUGLY_MEMORY_STATE_DIR": "",
        "REFLECT_DRAIN_MAX": "3",
        "PLUGLY_MEMORY_PG_DSN": "test-dsn",
        "HOME": "/example",
    }
    result = resolver.subprocess_env(original)
    assert result["REFLECT_STATE_DIR"] == ""
    assert result["PLUGLY_MEMORY_DRAIN_MAX"] == "3"
    assert result["REFLECT_PG_DSN"] == "test-dsn"
    assert result["HOME"] == "/example"
    assert original["REFLECT_STATE_DIR"] == "/legacy"
    assert "REFLECT_PG_DSN" not in original


def test_explicit_empty_mapping_does_not_read_process(resolver, monkeypatch):
    monkeypatch.setenv("PLUGLY_MEMORY_STATE_DIR", "/process")
    assert resolver.getenv("REFLECT_STATE_DIR", "/default", environ={}) == "/default"
    assert resolver.subprocess_env({}) == {}


def test_unrelated_variables_keep_existing_meaning(resolver):
    assert resolver.canonical_name("GLOBAL_LEARNINGS_PATH") == "GLOBAL_LEARNINGS_PATH"
    assert resolver.getenv("GLOBAL_LEARNINGS_PATH", environ={"GLOBAL_LEARNINGS_PATH": "/kb"}) == "/kb"


def test_engine_state_uses_canonical_and_legacy(monkeypatch, tmp_path):
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path / "old"))
    monkeypatch.setenv("PLUGLY_MEMORY_STATE_DIR", str(tmp_path / "new"))
    assert errors._state_dir() == tmp_path / "new"
    monkeypatch.delenv("PLUGLY_MEMORY_STATE_DIR")
    assert errors._state_dir() == tmp_path / "old"


def test_standalone_shell_exports_quote_values_without_execution(tmp_path):
    value = f"{tmp_path}/spaced ' directory; $(false)"
    env = {"PATH": os.environ["PATH"], "PLUGLY_MEMORY_STATE_DIR": value}
    # Shell consumes the helper's quoted exports as production hooks do.
    script = 'eval "$("$1" "$2" --shell)"; printf "%s" "$REFLECT_STATE_DIR"'
    result = subprocess.run(["sh", "-c", script, "identity-test", sys.executable, str(STANDALONE)], env=env, capture_output=True, text=True, check=True)
    assert result.stdout == value


def test_helper_copies_stay_identical():
    assert Path(identity.__file__).read_text() == STANDALONE.read_text()


def test_plugin_config_canonical_env_preserves_legacy_layering(monkeypatch):
    import reflect_config as plugin_config

    monkeypatch.setenv("REFLECT_DB_PATH", "/legacy/database.db")
    monkeypatch.setenv("PLUGLY_MEMORY_DB_PATH", "/canonical/database.db")
    baseline = {"storage": {"db_path": "/file/database.db", "artifacts_dir": "/unchanged"}}
    result = plugin_config._apply_env_overrides(baseline)
    assert result["storage"] == {
        "db_path": "/canonical/database.db",
        "artifacts_dir": "/unchanged",
    }
    monkeypatch.delenv("PLUGLY_MEMORY_DB_PATH")
    assert plugin_config._apply_env_overrides(baseline)["storage"]["db_path"] == "/legacy/database.db"


def test_plugin_event_hook_exports_both_runtime_payloads(monkeypatch):
    import reflect_events

    observed = {}
    monkeypatch.setenv("PLUGLY_MEMORY_EVENT", "stale-event")
    monkeypatch.setattr(reflect_events, "hook_for", lambda event: "example-command")
    monkeypatch.setattr(reflect_events.subprocess, "run", lambda *args, **kwargs: observed.update(kwargs))
    reflect_events._run_hook("learning.created", {"id": "test-note"})
    child_env = observed["env"]
    assert child_env["REFLECT_EVENT"] == child_env["PLUGLY_MEMORY_EVENT"] == "learning.created"
    assert child_env["REFLECT_EVENT_PAYLOAD"] == child_env["PLUGLY_MEMORY_EVENT_PAYLOAD"]


def test_standalone_hook_canonical_env_shares_queue_with_legacy(tmp_path):
    import json

    state = tmp_path / "state"
    payload = json.dumps({"session_id": "alias-test", "transcript_path": "/tmp/identity-alias-test.jsonl"})
    env = {key: value for key, value in os.environ.items() if not key.startswith(("REFLECT_", "PLUGLY_MEMORY_"))}
    hook = ROOT / "plugin/hooks/session_end_reflect.py"
    for overrides in (
        {"PLUGLY_MEMORY_STATE_DIR": str(state), "REFLECT_STATE_DIR": str(tmp_path / "unused")},
        {"REFLECT_STATE_DIR": str(state)},
    ):
        result = subprocess.run([sys.executable, str(hook)], input=payload, text=True, capture_output=True, env={**env, **overrides}, timeout=10, check=True)
        assert result.stdout == ""
    queued = (state / "pending_reflections.jsonl").read_text().splitlines()
    assert len(queued) == 1
    assert json.loads(queued[0])["session_id"] == "alias-test"
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize(
    ("legacy", "canonical", "expected"),
    [
        (None, None, 2.0),
        ("malformed", None, 2.0),
        ("1.25", None, 1.25),
        ("1.25", "3.5", 3.5),
        ("1.25", "malformed", 2.0),
        ("1.25", "", 2.0),
    ],
)
def test_skill_tier_threshold_defaults_and_alias_precedence(monkeypatch, legacy, canonical, expected):
    for name, value in (
        ("REFLECT_SKILL_TIER_MIN_SCORE", legacy),
        ("PLUGLY_MEMORY_SKILL_TIER_MIN_SCORE", canonical),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    hook_path = ROOT / "plugin/skills/recall/hooks/session_start_recall.py"
    spec = importlib.util.spec_from_file_location("identity_session_start_hook", hook_path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    assert hook.skill_tier_min_score() == expected


def _stub(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)


@pytest.mark.parametrize("name", ["plugly-memory", "reflect"])
def test_find_cli_falls_back_to_off_path_uv_tool_dir(resolver, monkeypatch, tmp_path, name):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nonexistent")
    assert resolver.find_cli() is None
    _stub(tmp_path / ".local/bin" / name)
    assert resolver.find_cli() == str(tmp_path / ".local/bin" / name)


def test_find_cli_prefers_path_then_canonical_name(resolver, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    on_path = tmp_path / "onpath"
    _stub(on_path / "reflect")
    _stub(tmp_path / ".local/bin/plugly-memory")
    monkeypatch.setenv("PATH", str(on_path))
    assert resolver.find_cli() == str(on_path / "reflect")
    _stub(on_path / "plugly-memory")
    assert resolver.find_cli() == str(on_path / "plugly-memory")


import json as _json


def _registry(home, entries):
    path = home / ".claude/plugins/installed_plugins.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps({"version": 2, "plugins": entries}))


def _settings(path, enabled):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps({"enabledPlugins": enabled}))


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return tmp_path


def test_plugin_roots_use_enabled_installs_of_either_identity(resolver, home):
    new, old, other = home / "n", home / "o", home / "x"
    for path in (new, old, other):
        path.mkdir()
    _registry(home, {
        "plugly-memory@plugly-memory": [{"scope": "user", "installPath": str(new)}],
        "reflect@ainb-reflect-memory": [{"scope": "user", "installPath": str(old)}],
        "unrelated@somewhere": [{"scope": "user", "installPath": str(other)}],
    })
    _settings(home / ".claude/settings.json", {
        "plugly-memory@plugly-memory": True, "reflect@ainb-reflect-memory": True, "unrelated@somewhere": True})
    assert sorted(resolver.plugin_roots(cwd=home)) == sorted([str(new), str(old)])


def test_a_disabled_or_unlisted_install_is_not_active(resolver, home):
    one, two = home / "one", home / "two"
    one.mkdir(); two.mkdir()
    _registry(home, {
        "plugly-memory@plugly-memory": [{"scope": "user", "installPath": str(one)}],
        "reflect@ainb-reflect-memory": [{"scope": "user", "installPath": str(two)}],
    })
    _settings(home / ".claude/settings.json", {"plugly-memory@plugly-memory": False})   # explicit off; the other is unlisted
    assert resolver.plugin_roots(cwd=home) == []


def test_project_scope_applies_only_inside_its_project_and_follows_project_settings(resolver, home):
    project, elsewhere, root = home / "proj", home / "else", home / "install"
    for path in (project, elsewhere, root):
        path.mkdir()
    _registry(home, {"plugly-memory@plugly-memory": [
        {"scope": "project", "projectPath": str(project), "installPath": str(root)}]})
    _settings(project / ".claude/settings.json", {"plugly-memory@plugly-memory": True})
    (project / "src").mkdir()
    assert resolver.plugin_roots(cwd=project / "src") == [str(root)]
    assert resolver.plugin_roots(cwd=elsewhere) == []                           # another project: not in scope
    _settings(project / ".claude/settings.local.json", {"plugly-memory@plugly-memory": False})
    assert resolver.plugin_roots(cwd=project) == []                             # local settings override project


def test_a_workspace_false_beats_a_user_true_for_a_user_scope_install(resolver, home):
    root, work = home / "install", home / "work"
    root.mkdir(); work.mkdir()
    _registry(home, {"plugly-memory@plugly-memory": [{"scope": "user", "installPath": str(root)}]})
    _settings(home / ".claude/settings.json", {"plugly-memory@plugly-memory": True})
    assert resolver.plugin_roots(cwd=work) == [str(root)]
    _settings(work / ".claude/settings.json", {"plugly-memory@plugly-memory": False})
    assert resolver.plugin_roots(cwd=work) == []                               # project false wins over user true
    _settings(work / ".claude/settings.json", {"plugly-memory@plugly-memory": True})
    _settings(work / ".claude/settings.local.json", {"plugly-memory@plugly-memory": False})
    assert resolver.plugin_roots(cwd=work) == []                               # local false wins too
    assert resolver.plugin_roots(cwd=home / "elsewhere") == [str(root)]        # other workspaces keep the user setting
    assert resolver.plugin_roots(environ={"CLAUDE_PROJECT_DIR": str(home / "elsewhere")}, cwd=work) == [str(root)]


def test_one_workspace_root_decides_both_settings_and_project_scope(resolver, home):
    proj, other, root = home / "proj", home / "other", home / "install"
    for path in (proj, other, root):
        path.mkdir()
    _registry(home, {"plugly-memory@plugly-memory": [
        {"scope": "project", "projectPath": str(proj), "installPath": str(root)}]})
    _settings(proj / ".claude/settings.json", {"plugly-memory@plugly-memory": True})
    env = {"CLAUDE_PROJECT_DIR": str(proj)}
    assert resolver.plugin_roots(environ=env, cwd=other) == [str(root)]        # the project dir wins over a stray cwd
    env = {"CLAUDE_PROJECT_DIR": str(other)}
    assert resolver.plugin_roots(environ=env, cwd=proj) == []                  # and the other way round


posix_only = pytest.mark.skipif(os.name == "nt", reason="runs extensionless shell-script fakes")


def _fake_python(path, reply):
    """An executable stand-in for an interpreter: prints `reply`, its own path, then its argv."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "{reply} $0 $*"\n')
    path.chmod(0o755)
    return path


def _launcher(path, *lines):
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o755)
    return str(path)


def _exec_line(python):
    return "'''exec' \"" + str(python) + "\" \"$0\" \"$@\""


def _expected(reply, python, resolver):
    """What the fake interpreter prints when run as `<python> -I <identity script> --distribution-conflict`."""
    return f"{reply} {python} -I {Path(resolver.__file__).resolve()} --distribution-conflict"


@pytest.fixture
def own_view(resolver, monkeypatch):
    monkeypatch.setattr(resolver, "distribution_conflict", lambda *a, **k: "this interpreter's view")


@posix_only
def test_the_hint_inspects_the_launchers_own_environment(resolver, own_view, tmp_path):
    python = _fake_python(tmp_path / "tool" / "bin" / "python3", "tool")
    launcher = _launcher(tmp_path / "plugly-memory", f"#!{python}", "print('x')")
    hint = resolver.launcher_failure_hint(launcher)
    assert hint == _expected("tool", python, resolver)                  # isolated, by the launcher's own path
    assert resolver.launcher_failure_hint() == "this interpreter's view"       # no launcher: this environment
    binary = tmp_path / "native"
    binary.write_bytes(b"\x7fELF")
    assert resolver.launcher_failure_hint(str(binary)) == "this interpreter's view"
    same = _launcher(tmp_path / "same", f"#!{sys.executable}")
    assert resolver.launcher_failure_hint(same) == "this interpreter's view"


@posix_only
def test_an_env_shebang_with_one_python_name_finds_it_on_path(resolver, own_view, monkeypatch, tmp_path):
    python = _fake_python(tmp_path / "bin" / "python3", "env")
    monkeypatch.setenv("PATH", f"{python.parent}{os.pathsep}{os.environ['PATH']}")
    launcher = _launcher(tmp_path / "plugly-memory", "#!/usr/bin/env python3", "print('x')")
    assert resolver.launcher_failure_hint(launcher) == _expected("env", python, resolver)


@posix_only
def test_launcher_interpreter_arguments_are_never_used(resolver, own_view, tmp_path):
    python = _fake_python(tmp_path / "tool" / "python3", "tool")
    launcher = _launcher(tmp_path / "plugly-memory", f"#!{python} -X utf8 -E", "print('x')")
    assert resolver.launcher_failure_hint(launcher) == _expected("tool", python, resolver)


@posix_only
def test_a_pip_or_uv_shell_launcher_is_read_from_its_exec_line(resolver, own_view, tmp_path):
    python = _fake_python(tmp_path / "venv" / "bin" / "python3.12", "venv")
    launcher = _launcher(tmp_path / "plugly-memory", "#!/bin/sh", _exec_line(python), "' '''", "import sys")
    assert resolver.launcher_failure_hint(launcher) == _expected("venv", python, resolver)


UV_RELOCATABLE = "'''exec' \"$(dirname -- \"$(realpath -- \"$0\")\")\"/'python3' \"$0\" \"$@\""


@posix_only
@pytest.mark.parametrize("lines", [
    ("#!/bin/sh", "exec something-else"),                      # a plain shell script: no interpreter to find
    ("#!/bin/bash", "echo hi"),
    ("#!/usr/bin/env node", "console.log(1)"),                 # not python
    ("#!/usr/bin/env -S python3 -X utf8", "x"),                # anything but one python name after env
    ("#!/usr/bin/env PYTHONPATH=/x python3", "x"),
    ("#!/usr/bin/env -S python3", "x"),
    ("#!/bin/sh", "EXEC:/nonexistent/python3"),                # points nowhere
    ("#!/bin/bash", "EXEC"),                                   # the exec line only counts under /bin/sh
    ("#!/bin/sh", "# comment", "EXEC"),                        # and only on line 2
    ("#!/bin/sh", UV_RELOCATABLE),                             # uv's relocatable form
    ("#!python3", "x"),                                        # a relative interpreter depends on the cwd
    ("#!/bin/sh -e", "EXEC"),                                  # the first line must be exactly #!/bin/sh
    ("#!sh", "EXEC"),                                          # a relative sh is not /bin/sh
    ("#!/usr/bin/sh", "EXEC"),
    ("#!env python3", "x"),                                    # env must be a recognised absolute path
    ("#!/opt/tools/env python3", "x"),
])
def test_a_launcher_without_a_plain_python_interpreter_falls_back_to_this_environment(
        resolver, own_view, monkeypatch, tmp_path, lines):
    python = _fake_python(tmp_path / "venv" / "bin" / "python3", "venv")
    monkeypatch.chdir(python.parent)                           # a real ./python3 here, so only an absolute path may count
    monkeypatch.setenv("PATH", f"{python.parent}{os.pathsep}{os.environ['PATH']}")
    lines = tuple(_exec_line(line[5:] or python) if line.startswith("EXEC") else line for line in lines)
    assert resolver.launcher_failure_hint(_launcher(tmp_path / "launcher", *lines)) == "this interpreter's view"


@posix_only
@pytest.mark.parametrize("name", ["dollar$x", "back`tick", "back\\slash"])
def test_a_shell_exec_path_with_expansion_characters_is_not_trusted(resolver, own_view, tmp_path, name):
    python = _fake_python(tmp_path / name / "python3", "venv")                 # a real file, so only the characters decide
    launcher = _launcher(tmp_path / "plugly-memory", "#!/bin/sh", _exec_line(python))
    assert resolver.launcher_failure_hint(launcher) == "this interpreter's view"


@posix_only
def test_an_env_python_found_through_a_relative_path_entry_is_not_used(resolver, own_view, monkeypatch, tmp_path):
    _fake_python(tmp_path / "relbin" / "python3", "rel")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "relbin")                                       # which() answers 'relbin/python3'
    launcher = _launcher(tmp_path / "plugly-memory", "#!/usr/bin/env python3")
    assert resolver.launcher_failure_hint(launcher) == "this interpreter's view"


@posix_only
def test_two_venvs_sharing_one_base_binary_stay_distinct(resolver, own_view, monkeypatch, tmp_path):
    base = _fake_python(tmp_path / "base" / "python3", "base")
    mine, theirs = tmp_path / "mine" / "bin" / "python3", tmp_path / "theirs" / "bin" / "python3"
    for link in (mine, theirs):
        link.parent.mkdir(parents=True)
        link.symlink_to(base)
    monkeypatch.setattr(sys, "executable", str(mine))
    launcher = _launcher(tmp_path / "plugly-memory", f"#!{theirs}", "print('x')")
    assert resolver.launcher_failure_hint(launcher).startswith(f"base {theirs} -I ")   # not mistaken for this venv


def test_the_cache_fallback_runs_only_when_no_registry_exists(resolver, home):
    cache = home / ".claude/plugins/cache"
    wanted = [cache / "m1/plugly-memory/6.0.0", cache / "m2/reflect/5.9.0"]
    for path in wanted + [cache / "m1/unrelated/1.0.0"]:
        path.mkdir(parents=True)
    assert sorted(resolver.plugin_roots(cwd=home)) == sorted(str(p) for p in wanted)   # no registry at all
    _registry(home, {"unrelated@somewhere": [{"scope": "user", "installPath": str(home)}]})
    assert resolver.plugin_roots(cwd=home) == []                                       # a registry exists: no fallback


def test_plugin_roots_ignore_a_broken_registry(resolver, home):
    registry = home / ".claude/plugins/installed_plugins.json"
    registry.parent.mkdir(parents=True)
    registry.write_text("{not json")
    (home / ".claude/plugins/cache/m/reflect/1.0.0").mkdir(parents=True)
    assert resolver.plugin_roots(cwd=home) == []                                       # corrupt is not "absent"


def _dist(site, name, version, files):
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    (info / "RECORD").write_text("".join(f"{f},,\n" for f in files))
    for name_ in files:                      # importlib.metadata skips RECORD entries that are not on disk
        target = site / name_
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("")


def test_both_distributions_owning_the_package_are_reported_with_a_repair_command(resolver, tmp_path):
    site = tmp_path / "site"
    _dist(site, "reflect-kb", "0.3.0", ["reflect_kb/__init__.py", "bin/reflect"])
    _dist(site, "plugly-memory", "0.4.0", ["reflect_kb/__init__.py", "plugly_memory/__init__.py"])
    message = resolver.distribution_conflict(path=[str(site)])
    assert message and "pip uninstall reflect-kb" in message
    assert "pip install --force-reinstall 'git+https://github.com/stevengonsalvez/plugly-memory.git'" in message
    assert "affected environment" in message


def test_the_bridge_and_a_lone_engine_are_not_a_conflict(resolver, tmp_path):
    site = tmp_path / "site"
    _dist(site, "reflect-kb", "0.4.0", [])                       # the bridge ships no files
    _dist(site, "plugly-memory", "0.4.0", ["reflect_kb/__init__.py"])
    assert resolver.distribution_conflict(path=[str(site)]) is None
    assert resolver.distribution_conflict(path=[str(tmp_path / "empty")]) is None


def test_a_missing_package_with_the_engine_installed_is_reported(resolver, tmp_path):
    site = tmp_path / "site"
    _dist(site, "plugly-memory", "0.4.0", ["reflect_kb/__init__.py"])
    message = resolver.distribution_conflict(path=[str(site)], package_importable=False)
    assert message and "git+https://github.com/stevengonsalvez/plugly-memory.git" in message


def test_the_default_scan_searches_the_interpreter_path_instead_of_passing_none(resolver, monkeypatch, tmp_path):
    from importlib import metadata

    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        if "path" in kwargs and kwargs["path"] is None:
            raise TypeError("'NoneType' object is not iterable")   # what the real call does
        return []

    monkeypatch.setattr(metadata, "distributions", fake)
    assert resolver.distribution_conflict() is None
    assert "path" not in seen


def test_a_failed_launcher_gets_the_repair_hint(resolver, monkeypatch):
    monkeypatch.setattr(resolver, "distribution_conflict", lambda *a, **k: "both claim reflect_kb: repair")
    assert resolver.launcher_failure_hint() == "both claim reflect_kb: repair"
    monkeypatch.setattr(resolver, "distribution_conflict", lambda *a, **k: 1 / 0)
    assert resolver.launcher_failure_hint() is None                      # a diagnostic never breaks the caller


def test_find_cli_prints_the_repair_command_when_it_finds_nothing(resolver, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(resolver, "distribution_conflict", lambda *a, **k: "both claim reflect_kb: pip uninstall reflect-kb ...")
    assert resolver.find_cli() is None
    assert "pip uninstall reflect-kb" in capsys.readouterr().err
