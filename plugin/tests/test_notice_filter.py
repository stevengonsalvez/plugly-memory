"""Wake/loop/orchestration notices skip recall; real prompts never do."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
sys.path.insert(0, str(PLUGIN_ROOT / "skills" / "recall" / "hooks"))

import notice_filter  # noqa: E402
import user_prompt_submit_recall as hook  # noqa: E402

@pytest.fixture(autouse=True)
def _no_caller_leak(monkeypatch):
    """The hook sets REFLECT_CALLER in os.environ; undo it after every test."""
    monkeypatch.setenv("REFLECT_CALLER", "x")
    monkeypatch.delenv("REFLECT_CALLER")


NOTICES = [
    ("Fallback wake: check the queue and continue", "fallback_wake"),
    ("  Fallback wake: nothing new", "fallback_wake"),
    ("You have 1 orchestration message waiting in your inbox", "orchestration_message"),
    ("You have 12 unread orchestration messages", "orchestration_message"),
    ("<<autonomous-loop-dynamic>>", "loop_sentinel"),
    ("  <<autonomous-loop-dynamic>>\n", "loop_sentinel"),
    ("<task-notification>\n<task-id>1</task-id>", "task_notification"),
]

REAL_PROMPTS = [
    "Why does the Fallback wake: message show up twice in the log?",
    "Fallback wake logic is broken, can you fix the timer?",
    "fallback wake handling in the scheduler needs a retry",
    "Do we have 1 orchestration message type or several?",
    "You have to fix the orchestration messages queue ordering",
    "Explain how the autonomous-loop sentinel works",
    "add a loop to retry the wake call three times",
    "Can you wake the daemon and check the cache hit rate?",
    "<<autonomous-loop-dynamic>>\nFix the failing test in src/foo.py",
    "<<autonomous-loop>> then rerun the suite and report",
]


@pytest.mark.parametrize(("prompt", "kind"), NOTICES)
def test_notice_is_recognised(prompt, kind):
    assert notice_filter.notice_kind(prompt) == kind


@pytest.mark.parametrize("prompt", REAL_PROMPTS)
def test_real_prompt_is_never_skipped(prompt):
    assert notice_filter.notice_kind(prompt) is None


def _run_hook(monkeypatch, tmp_path, prompt, capsys):
    calls = []
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(hook, "query_recall", lambda q, s: calls.append(q) or ("", []))
    monkeypatch.setattr(hook, "maybe_capture_minilearning", lambda *a: None)
    monkeypatch.setattr(hook, "maybe_capture_permission_reply", lambda *a: None)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({"session_id": "s1", "prompt": prompt})))
    with pytest.raises(SystemExit):
        hook._main_body()
    capsys.readouterr()
    return calls


def test_hook_skips_recall_for_a_notice_and_logs_hash_only(monkeypatch, tmp_path, capsys):
    prompt = "Fallback wake: check the queue and continue with the secret plan"
    assert _run_hook(monkeypatch, tmp_path, prompt, capsys) == []
    raw = (tmp_path / "notice-skips.jsonl").read_text()
    rec = json.loads(raw)
    assert rec["kind"] == "fallback_wake" and rec["chars"] == len(prompt)
    assert "secret" not in raw and len(rec["hash"]) == 12


def test_hook_still_recalls_a_real_prompt_that_looks_similar(monkeypatch, tmp_path, capsys):
    prompt = "Fallback wake logic is broken, can you fix the timer?"
    assert _run_hook(monkeypatch, tmp_path, prompt, capsys) == [prompt]
    assert not (tmp_path / "notice-skips.jsonl").exists()


def test_hook_tags_its_daemon_calls(monkeypatch, tmp_path, capsys):
    import os

    _run_hook(monkeypatch, tmp_path, "How do I make the embedding cache bigger?", capsys)
    assert os.environ["REFLECT_CALLER"] == "prompt_hook"


# ---------------------------------------------------------------- loop wake-ups, and prefixes the owner configures

@pytest.mark.parametrize(("prompt", "kind"), [
    ("[3 prior /loop wakeups in this session]\nCheck the deploy and report", "loop_wakeup"),
    ("[1 prior /loop wakeup]\nkeep going", "loop_wakeup"),
    # a /loop command that names no task: bare, interval only, sentinel only
    ("<command-message>loop</command-message>\n<command-name>/loop</command-name>", "loop_command"),
    ("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args></command-args>", "loop_command"),
    ("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args>5m</command-args>", "loop_command"),
    ("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args>every 10 minutes</command-args>", "loop_command"),
    ("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args><<autonomous-loop-dynamic>></command-args>", "loop_command"),
])
def test_a_loop_wake_up_is_a_notice(prompt, kind):
    assert notice_filter.notice_kind(prompt) == kind


def _loop(args: str) -> str:
    return f"<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args>{args}</command-args>"


@pytest.mark.parametrize(("args", "task"), [
    ("5m summarise the open pull requests", "summarise the open pull requests"),
    ("every 10 minutes summarise the open pull requests", "summarise the open pull requests"),
    ("summarise the open pull requests every 5m", "summarise the open pull requests every 5m"),
    ("<<autonomous-loop-dynamic>> then list the failing tests", "<<autonomous-loop-dynamic>> then list the failing tests"),
])
def test_a_loop_command_with_a_task_recalls_on_the_task_text(monkeypatch, tmp_path, capsys, args, task):
    assert notice_filter.notice_kind(_loop(args)) is None
    assert notice_filter.recall_query(_loop(args)) == task
    assert _run_hook(monkeypatch, tmp_path, _loop(args), capsys) == [task]
    assert not (tmp_path / "notice-skips.jsonl").exists()


def test_a_loop_command_with_a_task_too_short_to_search_does_not_recall(monkeypatch, tmp_path, capsys):
    assert _run_hook(monkeypatch, tmp_path, _loop("5m check CI"), capsys) == []


def test_a_loop_command_with_no_task_is_skipped_by_the_hook(monkeypatch, tmp_path, capsys):
    assert _run_hook(monkeypatch, tmp_path, _loop("5m"), capsys) == []
    assert json.loads((tmp_path / "notice-skips.jsonl").read_text())["kind"] == "loop_command"


def test_a_notice_wrapped_in_a_loop_command_is_still_a_notice(monkeypatch, tmp_path):
    _with_config(monkeypatch, tmp_path, '[recall]\nskip_prompt_prefixes = ["Ops-sweeper"]\n')
    assert notice_filter.notice_kind(_loop("5m [3 prior /loop wakeups in this session]\nCheck the deploy")) == "loop_wakeup"
    assert notice_filter.notice_kind(_loop("5m Ops-sweeper tick on host-1")) == "configured_prefix"
    assert notice_filter.notice_kind(_loop("5m Fallback wake: check the queue")) == "fallback_wake"
    assert notice_filter.notice_kind(_loop("5m summarise the open pull requests")) is None


def test_a_prompt_that_is_not_a_loop_command_is_its_own_query():
    assert notice_filter.recall_query("How do I make the embedding cache bigger?") == "How do I make the embedding cache bigger?"


def _with_config(monkeypatch, tmp_path, toml: str):
    import reflect_config

    cfg = tmp_path / "reflect.toml"
    cfg.write_text(toml)
    monkeypatch.setenv("REFLECT_CONFIG", str(cfg))
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path))
    reflect_config.load_config(force_reload=True)


@pytest.mark.parametrize("prompt", [
    "Ops-sweeper tick on host-1. Run date -u first",
    "  lane-x: the release cut is made, your holds are lifted",
])
def test_a_prompt_starting_with_a_configured_prefix_is_skipped(monkeypatch, tmp_path, prompt):
    _with_config(monkeypatch, tmp_path, '[recall]\nskip_prompt_prefixes = ["Ops-sweeper", "lane-x:"]\n')
    assert notice_filter.notice_kind(prompt) == "configured_prefix"


@pytest.mark.parametrize("prompt", [
    "Why does the Ops-sweeper tick fail on host-1?",       # the prefix only counts at the start
    "ops-sweeper tick on host-1",                          # case-sensitive
    "lane-y: something else",
])
def test_a_configured_prefix_matches_only_the_start_exactly(monkeypatch, tmp_path, prompt):
    _with_config(monkeypatch, tmp_path, '[recall]\nskip_prompt_prefixes = ["Ops-sweeper", "lane-x:"]\n')
    assert notice_filter.notice_kind(prompt) is None


@pytest.mark.parametrize("toml", ['[recall]\nskip_prompt_prefixes = "Ops"\n', '[recall]\nskip_prompt_prefixes = ["", "ab", 7]\n',
                                  "[recall\nbroken"])
def test_a_bad_prefix_setting_skips_nothing(monkeypatch, tmp_path, toml):
    _with_config(monkeypatch, tmp_path, toml)
    for prompt in REAL_PROMPTS + ["Ops-sweeper tick", "ab cd"]:
        assert notice_filter.notice_kind(prompt) is None


def test_the_hook_skips_recall_for_a_configured_prefix(monkeypatch, tmp_path, capsys):
    _with_config(monkeypatch, tmp_path, '[recall]\nskip_prompt_prefixes = ["Ops-sweeper"]\n')
    assert _run_hook(monkeypatch, tmp_path, "Ops-sweeper tick on host-1. Run date -u first", capsys) == []
    assert json.loads((tmp_path / "notice-skips.jsonl").read_text())["kind"] == "configured_prefix"
