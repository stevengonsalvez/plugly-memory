"""The drain's default writer is the single-shot extract path (5.2.5).

Why the default moved: the agentic loop re-sends its whole growing conversation
every turn, so on a real 1.5MB session it walked into the 200k context wall
mid-run and the writer rejected the next call with "prompt is too long".
Bounding the input (#34) does not save it — the growth is the loop, not the
input. Measured on the two transcripts from #34: agentic = 17 turns, 1.5M
tokens, $1.07, partial_max_turns with nothing captured; extract = 1 turn, 78k
tokens, $0.40, 3 learnings written.

These drive the real drain script; `agentic` must stay reachable via the env
var, because it is still the fallback whenever no slice exists.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import procgroup
import pytest

_DRAIN = Path(__file__).resolve().parents[1] / "hooks" / "reflect-drain-bg.sh"

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")


def _stub_claude(tmp_path: Path) -> Path:
    """Stub `claude` answering BOTH writer shapes.

    extract asks for a JSON action list as the result text; the agentic loop
    just wants a plain summary. Emitting an empty action list satisfies extract
    (captures nothing, no error) and is inert prose for agentic, so a single
    stub can prove which path the drain chose.
    """
    envelope = {
        "type": "result", "subtype": "success", "is_error": False,
        "result": "[]", "num_turns": 1, "total_cost_usd": 0.01,
        "usage": {"input_tokens": 900, "output_tokens": 10},
    }
    stub = tmp_path / "bin" / "claude"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text("#!/usr/bin/env bash\n" f"cat <<'EOF'\n{json.dumps(envelope)}\nEOF\n")
    stub.chmod(0o755)
    return stub


def _big_transcript(path: Path) -> Path:
    """Large enough that the #34 bound produces a slice even with the gate off."""
    rows = []
    while sum(len(r) for r in rows) < 200_000:
        i = len(rows)
        rows.append(json.dumps({
            "type": "user", "message": {"role": "user", "content":
                f"turn {i}: no, that's wrong, the root cause was a missing index. " + "x" * 300},
            "uuid": f"u{i}", "timestamp": "2026-08-11T10:00:00Z", "sessionId": "w"}))
        rows.append(json.dumps({
            "type": "assistant", "message": {"role": "assistant", "model": "claude-sonnet-5",
                "content": [{"type": "text", "text": f"turn {i}: fixed by catching it. " + "y" * 300}],
                "usage": {"input_tokens": 10, "output_tokens": 10}},
            "uuid": f"a{i}", "timestamp": "2026-08-11T10:00:30Z", "sessionId": "w"}))
    path.write_text("\n".join(rows) + "\n")
    return path


def _engine(tmp_path: Path, porcelain: bool = True) -> Path:
    """A stub `reflect`: `add --help` lists --porcelain only for an engine that has it."""
    flag = "  --porcelain  Also print one JSON line" if porcelain else ""
    stub = tmp_path / "bin" / "reflect"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(f'#!/usr/bin/env bash\nif [ "$2" = "--help" ]; then echo "{flag}"; fi\nexit 0\n')
    stub.chmod(0o755)
    return stub


def _run(state: Path, stub: Path, transcript: Path, **env_overrides):
    state.mkdir(parents=True, exist_ok=True)
    (state / "pending_reflections.jsonl").write_text(json.dumps({
        "session_id": "w", "transcript_path": str(transcript), "trigger": "stop",
        "cwd": "/", "scope": "session", "harness": "claude", "ts": "2026-08-11T10:01:00Z",
    }) + "\n")
    env = dict(os.environ)
    env.update({
        "REFLECT_STATE_DIR": str(state),
        "REFLECT_DRAIN_DRY_RUN": "0",
        "REFLECT_DRAIN_CLAUDE_BIN": str(stub),
        "REFLECT_DRAIN_DEBOUNCE_SEC": "0",
        "REFLECT_DRAIN_CASCADE": "0",
        "REFLECT_QUOTA_GATE": "0",
        "REFLECT_DRAIN_SKIP_REINDEX": "1",
        "REFLECT_QUIET_INSTALL_WARNING": "1",
        "REFLECT_DRAIN_MAX": "1",
    })
    if "REFLECT_DRAIN_REFLECT_BIN" not in env_overrides:
        env["REFLECT_DRAIN_REFLECT_BIN"] = str(_engine(state.parent))
    env.pop("REFLECT_DRAIN_WRITER", None)
    env.update({k: str(v) for k, v in env_overrides.items()})
    procgroup.run(["bash", str(_DRAIN)], env=env, capture_output=True,
                   text=True, timeout=180)
    return (state / "drain.log").read_text()


def test_extract_is_the_default_writer(tmp_path):
    log = _run(tmp_path / "state", _stub_claude(tmp_path),
               _big_transcript(tmp_path / "w.jsonl"))
    assert "extract:" in log, (
        "the drain did not take the single-shot extract path by default:\n" + log
    )


def test_agentic_is_still_reachable(tmp_path):
    log = _run(tmp_path / "state", _stub_claude(tmp_path),
               _big_transcript(tmp_path / "w.jsonl"),
               REFLECT_DRAIN_WRITER="agentic")
    assert "extract:" not in log, (
        "REFLECT_DRAIN_WRITER=agentic no longer selects the legacy loop:\n" + log
    )


def test_codex3_1_an_engine_without_porcelain_stops_the_run_and_leaves_the_queue_alone(tmp_path):
    state = tmp_path / "state"
    claude = _stub_claude(tmp_path)
    called = tmp_path / "claude-called"
    claude.write_text(claude.read_text().replace("cat <<", f"touch {called}\ncat <<", 1))
    log = _run(state, claude, _big_transcript(tmp_path / "w.jsonl"),
               REFLECT_DRAIN_REFLECT_BIN=_engine(tmp_path, porcelain=False))

    assert "INSTALL FAULT" in log and "engine too old" in log and "uv tool upgrade plugly-memory" in log
    assert not called.exists()                                        # no model call
    assert (state / "pending_reflections.jsonl").read_text().strip()   # still queued
    assert not (state / "retry-count.jsonl").exists() or not (state / "retry-count.jsonl").read_text().strip()
    poison = state / "poison-reflections.jsonl"
    assert not poison.exists() or not poison.read_text().strip()       # nothing quarantined



def _replay_env(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    # REFLECT_DB_PATH too: a value leaked by an earlier test would make every replay share one chunk-hash store
    return {"HOME": str(home), "REFLECT_DRAIN_CASCADE": "1", "REFLECT_DRAIN_CWD": str(tmp_path),
            "REFLECT_DB_PATH": str(home / ".reflect" / "reflect.db")}


def test_codex4_1_a_transcript_queued_on_an_old_engine_is_captured_after_the_upgrade(tmp_path):
    state = tmp_path / "state"
    called = tmp_path / "claude-called"
    claude = _stub_claude(tmp_path)
    claude.write_text(claude.read_text().replace("cat <<", f"touch {called}\ncat <<", 1))
    transcript = _big_transcript(tmp_path / "w.jsonl")
    env = _replay_env(tmp_path)

    _run(state, claude, transcript, REFLECT_DRAIN_REFLECT_BIN=_engine(tmp_path, porcelain=False), **env)
    assert not called.exists()
    assert (state / "pending_reflections.jsonl").read_text().strip()      # still queued after the old engine

    log = _run(state, claude, transcript, **env)                          # upgraded engine, same queue

    assert called.exists(), "the replay after the upgrade never reached the model:\n" + log
    assert "dup-chunk-hash" not in log


def test_codex4_3_a_kb_folder_mismatch_stops_the_run_with_the_queue_intact(tmp_path):
    state = tmp_path / "state"
    called = tmp_path / "claude-called"
    claude = _stub_claude(tmp_path)
    claude.write_text(claude.read_text().replace("cat <<", f"touch {called}\ncat <<", 1))
    env = _replay_env(tmp_path)

    log = _run(state, claude, _big_transcript(tmp_path / "w.jsonl"),
               GLOBAL_LEARNINGS_PATH=tmp_path / "engine-kb", REFLECT_LEARNINGS_DIR=tmp_path / "plugin-kb" / "documents",
               **env)

    assert "INSTALL FAULT" in log and str(tmp_path / "plugin-kb" / "documents") in log
    aborting = [line for line in log.splitlines() if "aborting run" in line]
    assert aborting and "same folder" in aborting[0]                  # the abort line names the fault
    assert not called.exists()
    assert (state / "pending_reflections.jsonl").read_text().strip()



def _claude_with_no_actions(tmp_path: Path, called: Path) -> Path:
    envelope = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
                "total_cost_usd": 0.01, "result": json.dumps({"actions": []}),
                "usage": {"input_tokens": 900, "output_tokens": 10}}
    stub = tmp_path / "bin" / "claude-noactions"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(f"#!/usr/bin/env bash\ntouch {called}\ncat <<'EOF'\n{json.dumps(envelope)}\nEOF\n")
    stub.chmod(0o755)
    return stub


def _flaky_engine(tmp_path: Path, ledger: Path) -> Path:
    """`add --help` answers once, every later probe hangs; `errors ...` calls (emit_error) are logged."""
    count = tmp_path / "probe-count"
    stub = tmp_path / "bin" / "flaky-reflect"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'if [ "$1" = "errors" ]; then echo "$*" >> {ledger}; exit 0; fi\n'
        'if [ "$2" = "--help" ]; then\n'
        f'  n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}\n'
        '  [ "$n" -ge 1 ] && sleep 60\n'
        '  echo "  --porcelain"; exit 0\n'
        'fi\nexit 0\n')
    stub.chmod(0o755)
    return stub


@pytest.mark.parametrize("cascade", ["1", "0"], ids=["cascade on", "cascade off"])
def test_codex5_1_one_passing_check_per_run_is_enough_a_later_probe_is_never_made(tmp_path, cascade):
    state = tmp_path / "state"
    called = tmp_path / "claude-called"
    claude = _claude_with_no_actions(tmp_path, called)
    env = {**_replay_env(tmp_path), "REFLECT_DRAIN_CASCADE": cascade}

    log = _run(state, claude, _big_transcript(tmp_path / "w.jsonl"),
               REFLECT_DRAIN_REFLECT_BIN=_flaky_engine(tmp_path, tmp_path / "errors"), **env)

    assert called.exists(), log
    outcomes = [json.loads(line)["outcome"] for line in (state / "drain-cost.jsonl").read_text().splitlines() if line.strip()]
    assert outcomes == ["ok"], (outcomes, log)
    assert not (state / "pending_reflections.jsonl").read_text().strip()      # captured, not requeued


def test_codex5_1_the_check_does_not_depend_on_the_cascade(tmp_path):
    state = tmp_path / "state"
    log = _run(state, _stub_claude(tmp_path), _big_transcript(tmp_path / "w.jsonl"),
               REFLECT_DRAIN_REFLECT_BIN=_engine(tmp_path, porcelain=False),
               **{**_replay_env(tmp_path), "REFLECT_DRAIN_CASCADE": "0"})

    assert "INSTALL FAULT" in log and "bounded input" not in log      # stopped before anything was sliced
    assert (state / "pending_reflections.jsonl").read_text().strip()


def test_codex5_2_a_lasting_check_failure_is_raised_as_an_error_not_only_logged(tmp_path):
    state = tmp_path / "state"
    ledger = tmp_path / "errors"
    log = _run(state, _stub_claude(tmp_path), _big_transcript(tmp_path / "w.jsonl"),
               REFLECT_DRAIN_REFLECT_BIN=_flaky_engine(tmp_path, ledger),
               **{**_replay_env(tmp_path), "REFLECT_DRAIN_CWD": str(tmp_path / "no-such-folder")})

    assert "INSTALL FAULT" in log
    assert "drain_install_fault" in (ledger.read_text() if ledger.exists() else ""), log
    assert (state / "pending_reflections.jsonl").read_text().strip()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
