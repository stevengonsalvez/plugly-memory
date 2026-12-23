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
