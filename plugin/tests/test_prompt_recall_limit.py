"""The recall on a sent prompt, and at a subagent start, ends all it started at its time limit.

The real hook runs with the real `uv`; only `recall.py` is a stand-in that is slow
and starts a process of its own, which beats into a file while alive.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

FAKE_RECALL = '''# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import os, subprocess, sys, time

beat = "import sys,time\\nfor _ in range(600):\\n open(sys.argv[1],'a').write('.'); time.sleep(0.05)"
if float(os.environ["FAKE_SLEEP"]):  # a recall in time leaves nothing behind
    subprocess.Popen([sys.executable, "-c", beat, os.environ["FAKE_BEAT"]],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(float(os.environ["FAKE_SLEEP"]))
print("- **[lrn-quick]** the note")
'''


def _prompt(tmp_path: Path, sleep: str, limit: str, recall: str = FAKE_RECALL) -> str:
    plugin = tmp_path / "plugin"
    if not plugin.exists():
        for part in ("hooks", "scripts", "skills/recall"):
            shutil.copytree(PLUGIN_ROOT / part, plugin / part, ignore=shutil.ignore_patterns("__pycache__"))
        (plugin / "skills/recall/scripts/recall.py").write_text(recall)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("REFLECT_", "RECALL_"))}
    env.update(REFLECT_STATE_DIR=str(tmp_path / "state"), REFLECT_RECALL_TIMEOUT=limit,
               FAKE_BEAT=str(tmp_path / "beat"), FAKE_SLEEP=sleep)
    run = subprocess.run(
        [sys.executable, str(plugin / "skills/recall/hooks/user_prompt_submit_recall.py")],
        input=json.dumps({"session_id": "s1", "prompt": "why does the payment client retry so often"}),
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"]


def test_a_cut_recall_leaves_no_process_behind(tmp_path):
    began = time.monotonic()
    assert _prompt(tmp_path, sleep="60", limit="4") == ""
    assert time.monotonic() - began < 20
    beat = tmp_path / "beat"
    seen = beat.stat().st_size  # premise: recall had started a process of its own
    time.sleep(0.5)
    assert beat.stat().st_size == seen, "a process the recall started is still running"


def test_a_recall_in_time_is_injected_as_before(tmp_path):
    assert "[lrn-quick]" in _prompt(tmp_path, sleep="0", limit="30")


def test_a_process_started_while_the_tree_is_being_ended_is_ended_too(tmp_path):
    """The stand-in keeps starting processes, as recall does when its limit falls between two waves."""
    wave = '''for _ in range(500):
    subprocess.Popen([sys.executable, "-c", beat, os.environ["FAKE_BEAT"]],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.02)
time.sleep(float(os.environ["FAKE_SLEEP"]))'''
    fake = FAKE_RECALL.replace('time.sleep(float(os.environ["FAKE_SLEEP"]))', wave)
    assert fake != FAKE_RECALL
    _prompt(tmp_path, sleep="1", limit="3", recall=fake)
    beat = tmp_path / "beat"
    time.sleep(0.5)
    seen = beat.stat().st_size
    time.sleep(0.7)
    assert beat.stat().st_size == seen, "a process started during the cleanup is still running"


def test_a_cut_recall_at_subagent_start_leaves_no_process_behind(tmp_path):
    _prompt(tmp_path, sleep="0", limit="30")  # lays out the copy of the plugin
    env = {k: v for k, v in os.environ.items() if not k.startswith(("REFLECT_", "RECALL_"))}
    env.update(REFLECT_STATE_DIR=str(tmp_path / "state"), REFLECT_SUBAGENT_RECALL_TIMEOUT="4",
               FAKE_BEAT=str(tmp_path / "beat"), FAKE_SLEEP="60")
    run = subprocess.run([sys.executable, str(tmp_path / "plugin/hooks/subagent_start_recall.py")],
                         input=json.dumps({"agent_type": "explorer"}), env=env,
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"] == ""
    beat = tmp_path / "beat"
    seen = beat.stat().st_size  # premise: recall had started a process of its own
    time.sleep(0.5)
    assert beat.stat().st_size == seen, "a process the recall started is still running"
