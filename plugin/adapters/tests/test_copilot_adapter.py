"""Tests for the Copilot adapter (plugins/reflect/adapters/copilot).

Copilot grew a native hook system (GA Feb 2026), so this adapter wires
full hook parity — but in **Copilot's own drop-in format**, which differs
from the Claude/Codex shape on every axis (camelCase events, flat arrays,
``version:1``, ``timeoutSec``, one owned file). These tests mirror the
Codex adapter's hook coverage retargeted to that native format and assert
the JSON is genuinely copilot-native, NOT claude-shaped.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ADAPTER_DIR = HERE.parent / "copilot"
ADAPTER = ADAPTER_DIR / "copilot_adapter.py"

sys.path.insert(0, str(ADAPTER_DIR))

import copilot_adapter  # noqa: E402


def _hooks_path(home: Path) -> Path:
    return home / ".copilot" / "hooks" / "plugly-memory.json"


@pytest.fixture(autouse=True)
def _sanity():
    assert ADAPTER.exists(), f"missing adapter script at {ADAPTER}"


# --- pointer / skill-deploy tests (kept + adapted) -----------------------

def test_find_plugin_root_resolves_to_reflect_dir():
    root = copilot_adapter.find_plugin_root()
    assert (root / "skills").is_dir()
    assert (root / "adapters").is_dir()
    assert (root / "hooks").is_dir()


def test_dry_run_reports_actions_without_touching_home(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--dry-run", "--home", str(tmp_path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "dry-run" in result.stdout
    assert "pointer:" in result.stdout
    assert "recall" in result.stdout
    # Native-format hint visible in the plan, but nothing written.
    assert "copilot-native" in result.stdout
    assert "camelCase events" in result.stdout
    assert not (tmp_path / ".copilot").exists()


def test_install_writes_pointer_files_under_dot_copilot(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr

    skills_root = tmp_path / ".copilot" / "skills"
    assert skills_root.is_dir()

    recall = skills_root / "recall" / "SKILL.md"
    reflect = skills_root / "plugly-memory" / "SKILL.md"
    assert recall.exists()
    assert reflect.exists()

    body = recall.read_text(encoding="utf-8")
    assert copilot_adapter.POINTER_MANAGED_BY in body
    assert "name: plugly-memory:recall" in body
    # Adapter must not have leaked into Claude/Codex dirs.
    assert not (tmp_path / ".claude").exists()
    assert not (tmp_path / ".codex").exists()


def test_install_syncs_recall_hooks_and_scripts(tmp_path):
    """Copilot needs the hook script files physically present so the
    command in reflect.json resolves at runtime. Validate the recall hook
    and the plugin-level reflect hooks both land under ~/.copilot/skills/."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    recall_hook = (
        tmp_path / ".copilot" / "skills" / "recall" / "hooks"
        / "session_start_recall.py"
    )
    assert recall_hook.exists()

    precompact = (
        tmp_path / ".copilot" / "skills" / "plugly-memory" / "hooks"
        / "precompact_reflect.py"
    )
    assert precompact.exists()

    drain = (
        tmp_path / ".copilot" / "skills" / "plugly-memory" / "hooks"
        / "reflect-drain-bg.sh"
    )
    assert drain.exists()


def test_install_deploys_new_hook_scripts_on_disk(tmp_path):
    """The capture hook scripts must physically exist under
    ~/.copilot/skills/ — otherwise the commands in reflect.json reference
    non-existent paths and the harness silently skips them."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    copilot_dir = tmp_path / ".copilot"
    expected = [
        copilot_dir / "skills" / "recall" / "hooks" / "user_prompt_submit_recall.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "posttooluse_minilearning.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "stop_reflect.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "notification_reflect.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "pretooluse_context.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "permission_request_reflect.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "posttoolusefailure_minilearning.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "subagent_start_recall.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "subagent_stop_reflect.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "session_end_reflect.py",
        copilot_dir / "skills" / "plugly-memory" / "hooks" / "error_occurred_reflect.py",
        # The cross-harness stdin helper must land too (under the umbrella).
        copilot_dir / "skills" / "plugly-memory" / "scripts" / "hook_input.py",
    ]
    for path in expected:
        assert path.exists(), f"missing on disk: {path}"


# --- native-format hook tests --------------------------------------------

def test_install_writes_reflect_json_with_all_six_hooks(tmp_path):
    """Default install wires all 6 reflect hooks across the 5 copilot
    events into ~/.copilot/hooks/reflect.json."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )

    hooks_path = _hooks_path(tmp_path)
    assert hooks_path.exists()
    cfg = json.loads(hooks_path.read_text())
    copilot_dir = tmp_path / ".copilot"

    def cmds(event: str) -> list[str]:
        return [e["command"] for e in cfg["hooks"][event]]

    assert copilot_adapter._render_recall_hook_command(copilot_dir) in cmds("sessionStart")
    assert copilot_adapter._render_drain_hook_command(copilot_dir) in cmds("sessionStart")
    assert copilot_adapter._render_precompact_hook_command(copilot_dir) in cmds("preCompact")
    assert copilot_adapter._render_posttooluse_minilearning_command(copilot_dir) in cmds("postToolUse")
    assert copilot_adapter._render_stop_reflect_command(copilot_dir) in cmds("agentStop")
    assert copilot_adapter._render_user_prompt_recall_command(copilot_dir) in cmds("userPromptSubmitted")
    assert copilot_adapter._render_notification_reflect_command(copilot_dir) in cmds("notification")
    assert copilot_adapter._render_pretooluse_context_command(copilot_dir) in cmds("preToolUse")
    assert copilot_adapter._render_permission_request_command(copilot_dir) in cmds("permissionRequest")
    assert copilot_adapter._render_posttooluse_failure_command(copilot_dir) in cmds("postToolUseFailure")
    assert copilot_adapter._render_subagent_start_recall_command(copilot_dir) in cmds("subagentStart")
    assert copilot_adapter._render_subagent_stop_reflect_command(copilot_dir) in cmds("subagentStop")
    assert copilot_adapter._render_session_end_reflect_command(copilot_dir) in cmds("sessionEnd")
    assert copilot_adapter._render_error_occurred_reflect_command(copilot_dir) in cmds("errorOccurred")

    # No surviving template placeholders in the persisted file.
    text = hooks_path.read_text()
    assert "{{" not in text
    assert "{home_tool_dir}" not in text


def test_reflect_json_is_copilot_native_not_claude_shaped(tmp_path):
    """The drop-in must be Copilot-native, not the Claude/Codex two-level
    shape. Assert: version:1, flat arrays per event, camelCase event keys,
    timeoutSec (not timeout), and the ABSENCE of the claude shape (no
    ``matcher`` key, no nested ``hooks`` inside entries)."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    cfg = json.loads(_hooks_path(tmp_path).read_text())

    # version:1 at top level.
    assert cfg["version"] == 1

    # camelCase event keys (NOT the PascalCase claude/codex names).
    events = set(cfg["hooks"].keys())
    assert events == {
        "sessionStart", "preCompact", "postToolUse",
        "agentStop", "userPromptSubmitted", "notification",
        "preToolUse", "permissionRequest", "postToolUseFailure",
        "subagentStart", "subagentStop", "sessionEnd", "errorOccurred",
    }
    for pascal in (
        "SessionStart", "PreCompact", "PostToolUse", "Stop",
        "UserPromptSubmit", "PreToolUse", "PermissionRequest",
        "SubagentStart", "SubagentStop", "SessionEnd",
    ):
        assert pascal not in cfg["hooks"]

    for event, entries in cfg["hooks"].items():
        # Flat array of command entries.
        assert isinstance(entries, list), event
        for entry in entries:
            assert entry["type"] == "command", entry
            assert "command" in entry, entry
            # NOT the claude two-level shape.
            assert "matcher" not in entry, f"{event} entry has claude matcher"
            assert "hooks" not in entry, f"{event} entry has nested hooks (claude shape)"
            # Copilot uses timeoutSec, never the claude `timeout` field.
            assert "timeout" not in entry, f"{event} entry uses claude `timeout`"

    # The drain entry carries timeoutSec.
    drain_entries = [
        e for e in cfg["hooks"]["sessionStart"] if "nohup" in e["command"]
    ]
    assert drain_entries, "drain entry missing"
    assert drain_entries[0]["timeoutSec"] == 5


def test_recall_commands_set_reflect_harness_env(tmp_path):
    """The uv-run hook commands must set REFLECT_HARNESS=copilot so the
    recall hooks emit the copilot additionalContext envelope and the stdin
    readers pick camelCase keys. The drain (a subshell) must NOT carry the
    prefix (invalid shell syntax before a subshell)."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    cfg = json.loads(_hooks_path(tmp_path).read_text())

    for event in (
        "preCompact", "postToolUse", "agentStop", "userPromptSubmitted",
        "notification", "preToolUse", "permissionRequest",
        "postToolUseFailure", "subagentStart", "subagentStop",
        "sessionEnd", "errorOccurred",
    ):
        for entry in cfg["hooks"][event]:
            assert entry["command"].startswith("REFLECT_HARNESS=copilot PLUGLY_MEMORY_HARNESS=copilot uv run "), entry

    ss = {("drain" if "nohup" in e["command"] else "recall"): e["command"]
          for e in cfg["hooks"]["sessionStart"]}
    assert ss["recall"].startswith("REFLECT_HARNESS=copilot PLUGLY_MEMORY_HARNESS=copilot uv run ")
    # Drain is a subshell — env prefix would be invalid there.
    assert not ss["drain"].startswith("REFLECT_HARNESS=")
    assert ss["drain"].startswith("(nohup ")


def test_install_no_hooks_flag_skips_reflect_json(tmp_path):
    subprocess.run(
        [sys.executable, str(ADAPTER), "install",
         "--home", str(tmp_path), "--no-hooks"],
        check=True, capture_output=True,
    )
    assert (tmp_path / ".copilot" / "skills" / "recall" / "SKILL.md").exists()
    assert not _hooks_path(tmp_path).exists()


def test_install_no_bg_drain_omits_drain_hook(tmp_path):
    """--no-bg-drain wires sessionStart-recall + the capture hooks but not
    the drain shell script."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install",
         "--home", str(tmp_path), "--no-bg-drain"],
        check=True, capture_output=True,
    )
    cfg = json.loads(_hooks_path(tmp_path).read_text())
    copilot_dir = tmp_path / ".copilot"
    ss_cmds = [e["command"] for e in cfg["hooks"]["sessionStart"]]
    assert copilot_adapter._render_recall_hook_command(copilot_dir) in ss_cmds
    assert copilot_adapter._render_drain_hook_command(copilot_dir) not in ss_cmds
    # preCompact still wired.
    pc_cmds = [e["command"] for e in cfg["hooks"]["preCompact"]]
    assert copilot_adapter._render_precompact_hook_command(copilot_dir) in pc_cmds


def test_install_idempotent_reflect_json(tmp_path):
    """Two installs in a row: each hook command appears exactly once."""
    for _ in range(2):
        subprocess.run(
            [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
            check=True, capture_output=True,
        )
    cfg = json.loads(_hooks_path(tmp_path).read_text())
    copilot_dir = tmp_path / ".copilot"
    ss_cmds = [e["command"] for e in cfg["hooks"]["sessionStart"]]
    assert ss_cmds.count(copilot_adapter._render_recall_hook_command(copilot_dir)) == 1
    assert ss_cmds.count(copilot_adapter._render_drain_hook_command(copilot_dir)) == 1
    # Exactly one entry under each single-command event.
    for event in (
        "preCompact", "postToolUse", "agentStop", "userPromptSubmitted",
        "notification", "preToolUse", "permissionRequest",
        "postToolUseFailure", "subagentStart", "subagentStop",
        "sessionEnd", "errorOccurred",
    ):
        assert len(cfg["hooks"][event]) == 1, event


def test_install_errors_on_corrupt_reflect_json(tmp_path):
    hooks_dir = tmp_path / ".copilot" / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "plugly-memory.json").write_text("{ not valid json")

    result = subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "plugly-memory.json" in result.stderr.lower()
    # The corrupt file must NOT have been clobbered.
    assert (hooks_dir / "plugly-memory.json").read_text() == "{ not valid json"


def test_install_preserves_foreign_json_in_hooks_dir(tmp_path):
    """The drop-in dir combines all *.json; we own only reflect.json.
    A foreign sibling (e.g. another tool's hooks) must survive install."""
    hooks_dir = tmp_path / ".copilot" / "hooks"
    hooks_dir.mkdir(parents=True)
    foreign = hooks_dir / "other-tool.json"
    foreign_content = json.dumps({"version": 1, "hooks": {"sessionStart": []}})
    foreign.write_text(foreign_content)

    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    assert _hooks_path(tmp_path).exists()
    assert foreign.read_text() == foreign_content


def test_uninstall_removes_reflect_json_and_leaves_foreign(tmp_path):
    """Uninstall deletes our reflect.json drop-in and leaves any foreign
    *.json siblings in the dir untouched."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    hooks_dir = tmp_path / ".copilot" / "hooks"
    foreign = hooks_dir / "other-tool.json"
    foreign.write_text('{"version":1,"hooks":{}}')

    subprocess.run(
        [sys.executable, str(ADAPTER), "uninstall", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )

    assert not _hooks_path(tmp_path).exists()
    assert foreign.exists()
    assert foreign.read_text() == '{"version":1,"hooks":{}}'


def test_uninstall_no_hooks_flag_leaves_reflect_json(tmp_path):
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    subprocess.run(
        [sys.executable, str(ADAPTER), "uninstall",
         "--home", str(tmp_path), "--no-hooks"],
        check=True, capture_output=True,
    )
    assert _hooks_path(tmp_path).exists()


# --- existing pointer-mechanic tests (kept) ------------------------------

def test_install_is_idempotent(tmp_path):
    for _ in range(2):
        subprocess.run(
            [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
            check=True, capture_output=True,
        )
    pointers = list((tmp_path / ".copilot" / "skills").rglob("SKILL.md"))
    assert len(pointers) >= 2  # recall + reflect at minimum


def test_install_is_idempotent_and_preserves_pre_seeded_user_files(tmp_path):
    """Re-running install must not destroy pre-existing user state under
    ~/.copilot/skills/. A hand-written file inside an adapter-managed skill
    dir must survive multiple install cycles."""
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    user_sibling = tmp_path / ".copilot" / "skills" / "recall" / "user-note.md"
    user_sibling.write_text("hand-written sibling", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True, text=True,
    )
    pointers = list((tmp_path / ".copilot" / "skills").rglob("SKILL.md"))
    assert len(pointers) >= 2
    assert user_sibling.read_text(encoding="utf-8") == "hand-written sibling"
    assert "refused to overwrite" not in result.stdout


def test_uninstall_removes_only_managed_pointers(tmp_path):
    subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        check=True, capture_output=True,
    )
    user_file = tmp_path / ".copilot" / "skills" / "recall" / "user-note.md"
    user_file.write_text("hand-written", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(ADAPTER), "uninstall", "--home", str(tmp_path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr

    assert not (tmp_path / ".copilot" / "skills" / "recall" / "SKILL.md").exists()
    assert user_file.exists()


def test_install_refuses_to_overwrite_non_pointer_skill_marker(tmp_path):
    """Sentinel-aware skip: hand-written SKILL.md siblings must NOT be
    silently replaced. Default install refuses and exits non-zero."""
    copilot_dir = tmp_path / ".copilot"
    (copilot_dir / "skills" / "recall").mkdir(parents=True)
    handwritten = "---\nname: user-handwritten\n---\nbody\n"
    target = copilot_dir / "skills" / "recall" / "SKILL.md"
    target.write_text(handwritten, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(ADAPTER), "install", "--home", str(tmp_path)],
        capture_output=True, text=True,
    )
    assert result.returncode != 0, result.stdout
    assert "refused to overwrite non-pointer file" in result.stdout
    assert target.read_text(encoding="utf-8") == handwritten


def test_install_force_replaces_non_pointer_skill_marker(tmp_path):
    """With ``--force`` the adapter explicitly replaces the foreign file."""
    copilot_dir = tmp_path / ".copilot"
    (copilot_dir / "skills" / "recall").mkdir(parents=True)
    target = copilot_dir / "skills" / "recall" / "SKILL.md"
    target.write_text(
        "---\nname: user-handwritten\n---\nbody\n", encoding="utf-8"
    )

    result = subprocess.run(
        [sys.executable, str(ADAPTER), "install",
         "--home", str(tmp_path), "--force"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "replaced non-pointer file" in result.stdout
    body = target.read_text(encoding="utf-8")
    assert copilot_adapter.POINTER_MANAGED_BY in body


# --- legacy drop-in ownership compares whole records ---------------------------

def _legacy_drop_in(tmp_path):
    copilot_dir = tmp_path / ".copilot"
    config = copilot_adapter._build_hooks_config(copilot_dir, with_bg_drain=True)
    for entries in config["hooks"].values():
        for entry in entries:
            entry["command"] = entry["command"].replace("/skills/plugly-memory/", "/skills/reflect/")
    path = copilot_dir / "hooks" / "reflect.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(config))
    return path, copilot_dir, config


def test_unmodified_legacy_drop_in_is_owned(tmp_path):
    path, copilot_dir, _ = _legacy_drop_in(tmp_path)
    assert copilot_adapter._owns_legacy_hooks(path, copilot_dir)


@pytest.mark.parametrize("change", [
    lambda e: e.update(timeoutSec=1),          # a user-tuned timeout
    lambda e: e.update(env={"X": "1"}),        # an extra field the adapter never writes
    lambda e: e.update(type="prompt"),         # a different record type
])
def test_customized_legacy_record_is_not_owned_and_install_refuses(tmp_path, change):
    path, copilot_dir, config = _legacy_drop_in(tmp_path)
    first_event = next(iter(config["hooks"]))
    change(config["hooks"][first_event][0])
    path.write_text(json.dumps(config))
    assert not copilot_adapter._owns_legacy_hooks(path, copilot_dir)
    with pytest.raises(RuntimeError, match="not a recognized legacy drop-in"):
        copilot_adapter.CopilotAdapter(script_file=ADAPTER)._write_hooks(
            copilot_dir / "hooks" / "plugly-memory.json", with_bg_drain=True)
    assert json.loads(path.read_text()) == config   # the user's file is untouched


def test_a_refused_legacy_file_survives_and_renaming_it_unblocks_the_install(tmp_path):
    path, copilot_dir, config = _legacy_drop_in(tmp_path)
    config["hooks"][next(iter(config["hooks"]))][0]["timeoutSec"] = 1
    path.write_text(json.dumps(config))
    original = path.read_bytes()
    adapter = copilot_adapter.CopilotAdapter(script_file=ADAPTER)
    target = copilot_dir / "hooks" / "plugly-memory.json"
    with pytest.raises(RuntimeError):
        adapter._write_hooks(target, with_bg_drain=True)
    assert path.read_bytes() == original and not target.exists()            # refused: nothing written, nothing lost
    adapter.uninstall_extra(home=tmp_path)
    assert path.read_bytes() == original                                    # uninstall leaves the user's file alone too
    kept = path.with_name("my-hooks.json")
    path.rename(kept)                                                       # the documented way to keep custom hooks
    adapter._write_hooks(target, with_bg_drain=True)
    assert kept.read_bytes() == original and target.exists()                # preserved byte for byte, install succeeded


_ENV = "REFLECT_HARNESS=copilot PLUGLY_MEMORY_HARNESS=copilot uv run"


def _expected_reflect_commands(copilot_dir):
    """The exact (event, command) pairs the install must leave, written out rather than derived."""
    d = str(copilot_dir)
    return [
        ("sessionStart", f"{_ENV} {d}/skills/recall/hooks/session_start_recall.py"),
        ("sessionStart", f"(nohup {d}/skills/plugly-memory/hooks/reflect-drain-bg.sh >/dev/null 2>&1 &) >/dev/null 2>&1"),
        ("preCompact", f"{_ENV} {d}/skills/plugly-memory/hooks/precompact_reflect.py --auto --verbose"),
        ("postToolUse", f"{_ENV} {d}/skills/plugly-memory/hooks/posttooluse_minilearning.py"),
        ("agentStop", f"{_ENV} {d}/skills/plugly-memory/hooks/stop_reflect.py"),
        ("userPromptSubmitted", f"{_ENV} {d}/skills/recall/hooks/user_prompt_submit_recall.py"),
        ("notification", f"{_ENV} {d}/skills/plugly-memory/hooks/notification_reflect.py"),
        ("preToolUse", f"{_ENV} {d}/skills/plugly-memory/hooks/pretooluse_context.py"),
        ("permissionRequest", f"{_ENV} {d}/skills/plugly-memory/hooks/permission_request_reflect.py"),
        ("postToolUseFailure", f"{_ENV} {d}/skills/plugly-memory/hooks/posttoolusefailure_minilearning.py"),
        ("subagentStart", f"{_ENV} {d}/skills/plugly-memory/hooks/subagent_start_recall.py"),
        ("subagentStop", f"{_ENV} {d}/skills/plugly-memory/hooks/subagent_stop_reflect.py"),
        ("sessionEnd", f"{_ENV} {d}/skills/plugly-memory/hooks/session_end_reflect.py"),
        ("errorOccurred", f"{_ENV} {d}/skills/plugly-memory/hooks/error_occurred_reflect.py"),
    ]


def test_a_renamed_custom_file_with_old_entries_removed_leaves_each_hook_once(tmp_path):
    from collections import Counter

    path, copilot_dir, config = _legacy_drop_in(tmp_path)
    custom = {"type": "prompt", "prompt": "mine", "timeoutSec": 5}               # no "command" field: not a reflect hook
    config["hooks"]["sessionStart"].append(custom)
    path.write_text(json.dumps(config))
    adapter = copilot_adapter.CopilotAdapter(script_file=ADAPTER)
    target = copilot_dir / "hooks" / "plugly-memory.json"
    with pytest.raises(RuntimeError):
        adapter._write_hooks(target, with_bg_drain=True)
    kept = path.with_name("my-hooks.json")
    path.rename(kept)
    mine = json.loads(kept.read_text())
    for entries in mine["hooks"].values():                                  # the user removes the old reflect entries
        entries[:] = [e for e in entries if "command" not in e]
    kept.write_text(json.dumps(mine))
    adapter._write_hooks(target, with_bg_drain=True)
    loaded = [(event, entry) for file in sorted(target.parent.glob("*.json"))   # Copilot loads every file there
              for event, entries in json.loads(file.read_text())["hooks"].items() for entry in entries]
    pairs = Counter((event, entry["command"]) for event, entry in loaded if "command" in entry)
    assert pairs == Counter(_expected_reflect_commands(copilot_dir))        # each exactly once, nothing extra
    assert [(event, entry) for event, entry in loaded if "command" not in entry] == [("sessionStart", custom)]


def test_extra_top_level_fields_or_duplicated_records_make_the_legacy_drop_in_the_users(tmp_path):
    path, copilot_dir, config = _legacy_drop_in(tmp_path)
    assert copilot_adapter._owns_legacy_hooks(path, copilot_dir)
    edited = json.loads(json.dumps(config))
    edited["customSetting"] = {"keep": "me"}
    path.write_text(json.dumps(edited))
    assert not copilot_adapter._owns_legacy_hooks(path, copilot_dir)
    duplicated = json.loads(json.dumps(config))
    event = next(iter(duplicated["hooks"]))
    duplicated["hooks"][event].append(dict(duplicated["hooks"][event][0]))
    path.write_text(json.dumps(duplicated))
    assert not copilot_adapter._owns_legacy_hooks(path, copilot_dir)


def test_a_legacy_drop_in_without_the_background_drain_is_still_recognised(tmp_path):
    copilot_dir = tmp_path / ".copilot"
    config = copilot_adapter._build_hooks_config(copilot_dir, with_bg_drain=False)
    for entries in config["hooks"].values():
        for entry in entries:
            entry["command"] = entry["command"].replace("/skills/plugly-memory/", "/skills/reflect/")
    path = copilot_dir / "hooks" / "reflect.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(config))
    assert copilot_adapter._owns_legacy_hooks(path, copilot_dir)
