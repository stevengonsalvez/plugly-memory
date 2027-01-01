"""Recall on a base install finds notes; when it cannot work at all it says so once.

`recall.py` runs for real in a subprocess against a stand-in `reflect` command on
PATH. The base-install case runs the engine itself with the graph extras blocked.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import reflect_kb

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
RECALL = PLUGIN_ROOT / "skills" / "recall" / "scripts" / "recall.py"
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
sys.path.insert(0, str(PLUGIN_ROOT / "skills" / "recall" / "hooks"))

import user_prompt_submit_recall as hook  # noqa: E402

NOTE = (
    '---\nid: lrn-retry\ntitle: "Retry loop hammered the payment gateway"\nconfidence: high\n---\n\n'
    "# Retry loop hammered the payment gateway\n\nUse exponential backoff with jitter and an idempotency key.\n"
)
QUERY = "payment client retrying with no backoff"


def _reflect(tmp_path: Path, script: str | None) -> Path:
    """A bin dir holding a `reflect` that runs ``script`` (none: no reflect on PATH)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if script is not None:
        path = bin_dir / "reflect"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def _search_says(tmp_path: Path, payload: dict) -> Path:
    """A `reflect` whose `search` prints ``payload`` and exits 0."""
    (tmp_path / "answer.json").write_text(json.dumps(payload))
    return _reflect(tmp_path, f'[ "$1" = search ] && cat "{tmp_path}/answer.json"')


def _recall(tmp_path: Path, bin_dir: Path, **extra: str) -> subprocess.CompletedProcess:
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "REFLECT_STATE_DIR": str(tmp_path / "state"),
        "RECALL_LEARNINGS_ROOT": str(tmp_path / "learnings"),
        "REFLECT_NO_DAEMON": "1",
        **extra,
    }
    (tmp_path / "home").mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, str(RECALL), QUERY, "--no-cache", "--no-gap-log", "--no-followup"],
        env=env, capture_output=True, text=True, timeout=120,
    )


# ------------------------------------------------------------ recall.py on a base install

def test_recall_finds_the_note_on_a_base_install(tmp_path):
    docs = tmp_path / "kb" / "documents"
    docs.mkdir(parents=True)
    (docs / "lrn-retry.md").write_text(NOTE)
    src = Path(reflect_kb.__file__).parent.parent
    block = ("import sys\nfor m in ('networkx', 'nano_graphrag', 'sentence_transformers'): sys.modules[m] = None\n"
             "from reflect_kb.cli.main import main\nmain()\n")
    bin_dir = _reflect(tmp_path, f'exec "{sys.executable}" -c "$REFLECT_BLOCK" "$@"')
    run = _recall(tmp_path, bin_dir, REFLECT_BLOCK=block, PYTHONPATH=str(src),
                  GLOBAL_LEARNINGS_PATH=str(tmp_path / "kb"))
    assert run.returncode == 0 and run.stderr.strip() == ""
    assert "[lrn-retry]" in run.stdout and "Retry loop hammered the payment gateway" in run.stdout


# ------------------------------------------------------------ recall.py says when it cannot search

def test_recall_says_when_the_reflect_command_is_missing(tmp_path):
    run = _recall(tmp_path, _reflect(tmp_path, None))
    assert run.returncode == 0 and run.stdout == ""
    assert run.stderr.strip() == "recall unavailable: the reflect command is not installed"


def test_recall_says_when_search_fails_even_though_reflect_exits_zero(tmp_path):
    failed = {"query": QUERY, "mode": "naive", "error": "No module named 'networkx'", "results": []}
    run = _recall(tmp_path, _search_says(tmp_path, failed))
    assert run.returncode == 0 and run.stdout == ""
    assert run.stderr.strip() == "recall unavailable: reflect search failed: No module named 'networkx'"


def test_recall_with_no_matching_note_is_quiet(tmp_path):
    none = {"query": QUERY, "mode": "naive", "results": [], "message": "No results found"}
    run = _recall(tmp_path, _search_says(tmp_path, none))
    assert run.returncode == 0 and run.stdout == "" and run.stderr == ""


# ------------------------------------------------------------ the hook says so once per session

@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("REFLECT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(hook, "UV_BIN", "/usr/bin/uv")
    monkeypatch.setattr(hook, "find_recall_script", lambda: Path("/x/recall.py"))
    return tmp_path


def _ran(monkeypatch, returncode=0, stdout="", stderr="", raises=None):
    def run(cmd, limit):
        if raises:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    monkeypatch.setattr(hook, "_run_to_limit", run)


def _prompt(monkeypatch, session: str) -> str:
    monkeypatch.setattr(hook, "maybe_capture_minilearning", lambda *a: None)
    monkeypatch.setattr(hook, "maybe_capture_permission_reply", lambda *a: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"session_id": session, "prompt": "why does the payment client retry so often"})))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    with pytest.raises(SystemExit):
        hook._main_body()
    return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]


def test_the_hook_says_recall_is_down_once_then_stays_quiet(state, monkeypatch):
    _ran(monkeypatch, stderr="recall unavailable: the reflect command is not installed\n")
    first = _prompt(monkeypatch, "s1")
    assert "recall is not working (the reflect command is not installed)" in first
    assert "\n" not in first
    assert _prompt(monkeypatch, "s1") == ""
    assert "recall is not working" in _prompt(monkeypatch, "s2")  # a new session hears it once more


@pytest.mark.parametrize("ran", [
    {"returncode": 3, "stderr": "boom"},
    {"returncode": 0, "stderr": "recall unavailable: reflect search failed: x"},
])
def test_a_crash_or_a_failed_search_is_reported(state, monkeypatch, ran):
    _ran(monkeypatch, **ran)
    assert "recall is not working" in _prompt(monkeypatch, "s1")


def test_a_missing_recall_script_is_reported(state, monkeypatch):
    monkeypatch.setattr(hook, "find_recall_script", lambda: None)
    assert "(the recall script was not found)" in _prompt(monkeypatch, "s1")


@pytest.mark.parametrize("ran", [
    {"returncode": 0},  # ran fine, nothing matched
    {"raises": subprocess.TimeoutExpired("recall", 30)},  # slow, not broken
])
def test_a_quiet_or_slow_recall_says_nothing(state, monkeypatch, ran):
    _ran(monkeypatch, **ran)
    assert _prompt(monkeypatch, "s1") == ""
    assert not (state / "recall-unavailable").exists()
