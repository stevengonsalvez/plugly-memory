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
import time
from pathlib import Path

import procgroup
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
    ledger = tmp_path / "errors-ledger"
    reflect = _exe(tmp_path / "bin" / "reflect",
                   f'if [ "$2" = "--help" ]; then echo "  --porcelain"; exit 0; fi\necho "$*" >> {ledger}\nexit 0\n')
    # The drain's guards (graphml repair etc.) are best-effort; only the rc path matters.
    procgroup.run(["bash", str(Path(__file__).resolve().parents[1] / "hooks" / "reflect-drain-bg.sh")],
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
    errors = ledger.read_text() if ledger.exists() else ""     # what emit_error appended
    return seen, logs, errors


@pytest.mark.skipif(not _REAL_TIMEOUT, reason="needs GNU timeout")
def test_rc_124_is_incomplete_not_a_reindex_failure(tmp_path):
    seen, logs, errors = _drain_with_reindex_rc(tmp_path, 124)

    assert seen.exists(), f"drain never reached the reindex step:\n{logs[-1500:]}"
    assert "reindex incomplete" in logs
    assert "--kind reindex_fail" not in errors and "reindex returned non-zero" not in logs


@pytest.mark.skipif(not _REAL_TIMEOUT, reason="needs GNU timeout")
def test_reindex_timeout_sends_kill_after_term(tmp_path):
    seen, _logs, _errors = _drain_with_reindex_rc(tmp_path, 75)

    assert "-k 30 300" in seen.read_text()


@pytest.mark.skipif(not _REAL_TIMEOUT, reason="needs GNU timeout")
def test_other_nonzero_rc_is_still_a_failure(tmp_path):
    _seen, logs, errors = _drain_with_reindex_rc(tmp_path, 1)

    assert "reindex returned non-zero" in logs
    assert "--kind reindex_fail" in errors               # structured, not just log copy


# ── no timeout binary: the pure-bash watchdog must enforce the same contract ──

def _watchdog_run(tmp_path: Path, call: str, stdin: str | None = None):
    """Run `_to` from the real script with neither `timeout` nor `gtimeout` on PATH."""
    script = (Path(__file__).resolve().parents[1] / "hooks" / "reflect-drain-bg.sh").read_text()
    body = script[script.index("_to() {"):script.index("# Run a reflect_kb.errors subcommand")]
    bindir = tmp_path / "nobin"
    bindir.mkdir(exist_ok=True)
    for tool in ("bash", "sleep", "cat", "echo", "rm"):
        found = shutil.which(tool)
        if found and not (bindir / tool).exists():
            (bindir / tool).symlink_to(found)
    harness = tmp_path / "harness.sh"
    harness.write_text(body + "\n" + call + "\n")
    assert not shutil.which("timeout", path=str(bindir))
    assert not shutil.which("gtimeout", path=str(bindir))
    t0 = time.monotonic()
    out = procgroup.run([shutil.which("bash"), str(harness)], capture_output=True, text=True, check=False,
                         input=stdin, timeout=60, env={"PATH": str(bindir)})
    return out, time.monotonic() - t0


def test_watchdog_kills_a_child_that_ignores_term(tmp_path):
    out, took = _watchdog_run(tmp_path, """_to -k 1 1 bash -c 'trap "" TERM; while :; do sleep 0.2; done'; echo "rc=$?" """)

    assert "rc=137" in out.stdout, out
    assert took < 15


def test_watchdog_reports_124_when_the_child_exits_75_after_term(tmp_path):
    out, _ = _watchdog_run(tmp_path, """_to -k 5 1 bash -c 'trap "exit 75" TERM; while :; do sleep 0.2; done'; echo "rc=$?" """)

    assert "rc=124" in out.stdout, out


def test_watchdog_passes_through_a_fast_childs_rc_and_stdin_and_does_not_wait(tmp_path):
    out, took = _watchdog_run(tmp_path, """_to 30 bash -c 'exit 3'; echo "rc=$?"; echo hi | _to 30 cat""")

    assert "rc=3" in out.stdout and "hi" in out.stdout, out
    assert took < 10
