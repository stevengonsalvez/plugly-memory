# ABOUTME: Drain must treat GNU timeout's rc 124 on the reindex call as incomplete, not failed,
# ABOUTME: and must pass -k so a hung batch cannot wedge the drain.
"""`reflect reindex` finishes its current batch on SIGTERM (exit 75).

GNU ``timeout`` returns 124 once it has sent the signal, even when the child
then exits 75, so the drain would log ``reindex_fail`` for a healthy resumable
stop. And since the child now waits for its batch, a hung batch needs
``timeout -k`` or the drain waits forever.

These tests run the REAL drain script with a stub ``timeout`` on PATH that
reports 124 for the reindex call (and delegates every other call).
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from test_drain_silent_success import Drain

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")

_REAL_TIMEOUT = shutil.which("timeout") or shutil.which("gtimeout")


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _drain_with_reindex_rc(tmp_path: Path, rc: int):
    d = Drain(tmp_path, {
        "type": "result", "subtype": "success", "is_error": False,
        "result": "Captured 1 learning.", "num_turns": 2, "total_cost_usd": 0.31,
        "usage": {"input_tokens": 1200, "output_tokens": 400},
    })
    d.enqueue()
    seen = tmp_path / "timeout-args"
    # The reindex call is the only one whose argv ends in `reindex ...`.
    _exe(tmp_path / "bin" / "timeout",
         f'if [[ "$*" == *" reindex"* ]]; then echo "$*" >> {seen}; exit {rc}; fi\n'
         f'exec {_REAL_TIMEOUT} "$@"\n')
    reflect = _exe(tmp_path / "bin" / "reflect", "exit 0\n")
    # The drain's guards (graphml repair etc.) are best-effort; only the rc path matters.
    subprocess.run(["bash", str(Path(__file__).resolve().parents[1] / "hooks" / "reflect-drain-bg.sh")],
                   timeout=180, capture_output=True, check=False, env={
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "REFLECT_STATE_DIR": str(d.state),
        "REFLECT_DRAIN_DRY_RUN": "0",
        "REFLECT_DRAIN_MAX": "1",
        "REFLECT_DRAIN_DEBOUNCE_SEC": "0",
        "REFLECT_DRAIN_CLAUDE_BIN": str(d.stub),
        "REFLECT_DRAIN_REFLECT_BIN": str(reflect),
        "REFLECT_DRAIN_CASCADE": "0",
        "REFLECT_QUOTA_GATE": "0",
    })
    logs = "\n".join(p.read_text() for p in d.state.rglob("*.log"))
    errors = "\n".join(p.read_text() for p in d.state.rglob("*.jsonl") if "error" in p.name)
    return seen, logs, errors


@pytest.mark.skipif(not _REAL_TIMEOUT, reason="needs GNU timeout")
def test_rc_124_is_incomplete_not_a_reindex_failure(tmp_path):
    seen, logs, errors = _drain_with_reindex_rc(tmp_path, 124)

    assert seen.exists(), f"drain never reached the reindex step:\n{logs[-1500:]}"
    assert "reindex incomplete" in logs
    assert "reindex_fail" not in errors and "reindex returned non-zero" not in logs


@pytest.mark.skipif(not _REAL_TIMEOUT, reason="needs GNU timeout")
def test_reindex_timeout_sends_kill_after_term(tmp_path):
    seen, _logs, _errors = _drain_with_reindex_rc(tmp_path, 75)

    assert "-k 30 300" in seen.read_text()


@pytest.mark.skipif(not _REAL_TIMEOUT, reason="needs GNU timeout")
def test_other_nonzero_rc_is_still_a_failure(tmp_path):
    _seen, logs, _errors = _drain_with_reindex_rc(tmp_path, 1)

    assert "reindex returned non-zero" in logs
