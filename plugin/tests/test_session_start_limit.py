"""The recall at session start never holds a chat up: a time limit, and a result kept per folder.

The real hook runs with the real `uv`; only `recall.py` is a stand-in that can be
made slow and starts a process of its own, which beats into a file while alive.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
LIMIT_S = 2.0

FAKE_RECALL = '''# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import os, subprocess, sys, time

if "json" in sys.argv:  # the skills probe: nothing there
    print("{}")
    sys.exit(0)
with open(os.environ["FAKE_STARTS"], "a") as f:
    f.write("x")
beat = "import sys,time\\nfor _ in range(600):\\n open(sys.argv[1],'a').write('.'); time.sleep(0.05)"
child = subprocess.Popen([sys.executable, "-c", beat, os.environ["FAKE_BEAT"]],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(float(os.environ["FAKE_SLEEP"]))
print("- **[lrn-late]** the note")
'''


@pytest.fixture
def box(tmp_path):
    """A copy of the plugin's hook with the stand-in recall, and a project folder."""
    plugin = tmp_path / "plugin"
    for part in ("scripts", "skills/recall"):
        shutil.copytree(PLUGIN_ROOT / part, plugin / part, ignore=shutil.ignore_patterns("__pycache__"))
    (plugin / "skills/recall/scripts/recall.py").write_text(FAKE_RECALL)
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    (project / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("REFLECT_", "RECALL_", "GLOBAL_LEARNINGS"))}
    env.update(
        CLAUDE_PROJECT_DIR=str(project),
        REFLECT_STATE_DIR=str(tmp_path / "state"),
        FAKE_STARTS=str(tmp_path / "starts"),
        FAKE_BEAT=str(tmp_path / "beat"),
        FAKE_SLEEP="0",
    )
    return tmp_path, plugin / "skills/recall/hooks/session_start_recall.py", project, env


def start(box, **extra) -> tuple[str, float]:
    tmp_path, hook, project, env = box
    began = time.monotonic()
    run = subprocess.run([sys.executable, str(hook)], input="{}", cwd=project,
                         env={**env, **extra}, capture_output=True, text=True, timeout=120)
    took = time.monotonic() - began
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"], took


def entries(box) -> list[Path]:
    return sorted((box[0] / "state" / "session-start-cache").glob("*.json"))


def wait_until(condition, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.1)


def idle(box) -> bool:
    return not list((box[0] / "state" / "session-start-cache").glob("*.lock"))


def beats(box) -> int:
    path = box[0] / "beat"
    return path.stat().st_size if path.exists() else 0


def test_a_slow_recall_gives_nothing_within_the_limit_and_leaves_no_process(box):
    context, took = start(box, FAKE_SLEEP="60", REFLECT_SESSION_RECALL_CAP_S="6")
    assert context == "" and took < LIMIT_S
    wait_until(lambda: idle(box))
    assert beats(box) > 0  # premise: recall had started a process of its own
    seen = beats(box)
    time.sleep(0.5)
    assert beats(box) == seen, "a process the recall started is still running"
    assert not entries(box)


def test_a_late_result_serves_the_next_start(box):
    context, took = start(box, FAKE_SLEEP="4")
    assert context == "" and took < LIMIT_S
    wait_until(lambda: entries(box) and idle(box))
    context, took = start(box, FAKE_SLEEP="60", REFLECT_SESSION_RECALL_CAP_S="1")
    assert "[lrn-late]" in context and took < LIMIT_S
    wait_until(lambda: idle(box))
    assert "[lrn-late]" in start(box, REFLECT_SESSION_RECALL_CAP_S="1")[0]  # a cut refresh keeps the entry


def test_a_quick_recall_is_used_at_once(box):
    context, took = start(box)
    assert "[lrn-late]" in context and took < LIMIT_S


def test_two_starts_in_one_folder_run_one_recall(box):
    start(box, FAKE_SLEEP="5")
    start(box, FAKE_SLEEP="5")
    wait_until(lambda: idle(box))
    assert (box[0] / "starts").read_text() == "x"


def test_an_entry_older_than_a_day_or_of_another_branch_is_not_used(box):
    start(box)
    wait_until(lambda: entries(box) and idle(box))
    (entry,) = entries(box)
    old = json.loads(entry.read_text())
    old["written"] -= 25 * 3600
    entry.write_text(json.dumps(old))
    assert start(box, FAKE_SLEEP="60", REFLECT_SESSION_RECALL_CAP_S="1")[0] == ""
    wait_until(lambda: idle(box))

    entry.write_text(json.dumps({**old, "written": time.time()}))
    assert "[lrn-late]" in start(box, FAKE_SLEEP="60", REFLECT_SESSION_RECALL_CAP_S="1")[0]
    wait_until(lambda: idle(box))
    (box[2] / ".git" / "HEAD").write_text("ref: refs/heads/other\n")
    assert start(box, FAKE_SLEEP="60", REFLECT_SESSION_RECALL_CAP_S="1")[0] == ""
    wait_until(lambda: idle(box))


def test_at_most_two_jobs_run_on_one_computer(box):
    tmp_path, hook, project, env = box
    for n in range(3):
        folder = tmp_path / f"project-{n}"
        folder.mkdir()
        context, took = start((tmp_path, hook, folder, {**env, "CLAUDE_PROJECT_DIR": str(folder)}), FAKE_SLEEP="5")
        assert context == "" and took < LIMIT_S
    wait_until(lambda: idle(box))
    assert (tmp_path / "starts").read_text() == "xx"
    start(box)
    wait_until(lambda: idle(box))
    assert (tmp_path / "starts").read_text() == "xxx"  # the slots are free again


def test_a_recall_that_finds_nothing_removes_the_entry_and_a_broken_one_keeps_it(box):
    start(box)
    wait_until(lambda: entries(box) and idle(box))
    recall = box[1].parents[1] / "scripts" / "recall.py"
    head = FAKE_RECALL.split("import os")[0]

    recall.write_text(head + "import sys\nsys.exit(1)\n")
    assert "[lrn-late]" in start(box)[0]
    wait_until(lambda: idle(box))
    assert entries(box)

    recall.write_text(head + "print('')\n")
    start(box)
    wait_until(lambda: idle(box))
    assert not entries(box)
    assert start(box)[0] == ""
    wait_until(lambda: idle(box))


def test_another_recall_scope_does_not_use_the_entry(box):
    start(box, RECALL_LEARNINGS_ROOT=str(box[0] / "notes-a"))
    wait_until(lambda: entries(box) and idle(box))
    for scope in ({"RECALL_LEARNINGS_ROOT": str(box[0] / "notes-b")}, {"RECALL_GLOBAL": "1"},
                  {"RECALL_ALL_BRANCHES": "1"}):
        assert start(box, FAKE_SLEEP="60", REFLECT_SESSION_RECALL_CAP_S="1", **scope)[0] == ""
        wait_until(lambda: idle(box))


def test_a_branch_switch_while_the_job_runs_stores_nothing(box):
    start(box, FAKE_SLEEP="4")
    wait_until(lambda: (box[0] / "starts").exists())
    (box[2] / ".git" / "HEAD").write_text("ref: refs/heads/other\n")
    wait_until(lambda: idle(box))
    assert not entries(box)


def test_a_missing_recall_script_keeps_the_entry(box):
    start(box)
    wait_until(lambda: entries(box) and idle(box))
    (box[1].parents[1] / "scripts" / "recall.py").unlink()
    assert "[lrn-late]" in start(box)[0]
    wait_until(lambda: idle(box))
    assert entries(box)


def test_ambient_slots_show_even_while_the_recall_is_late(box):
    slots = {"REFLECT_SLOTS": "1", "REFLECT_DB_PATH": str(box[0] / "reflect.db")}
    start(box, **slots)
    wait_until(lambda: idle(box))
    sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
    import reflect_db

    conn = reflect_db.get_conn(box[0] / "reflect.db")
    project = reflect_db.derive_slot_project_id(box[2])
    reflect_db.ensure_default_slots(project, conn=conn)
    written = reflect_db.slot_append(reflect_db.DEFAULT_SLOTS[0]["name"], "pinned-note-here", project_id=project, conn=conn)
    assert written["ok"], written
    for entry in entries(box):
        entry.unlink()
    context, took = start(box, FAKE_SLEEP="60", REFLECT_SESSION_RECALL_CAP_S="4", **slots)
    assert "pinned-note-here" in context and "lrn-late" not in context and took < LIMIT_S
    wait_until(lambda: idle(box))
