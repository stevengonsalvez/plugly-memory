"""#102: the scanner runs once for many notes, with the same verdicts as one run each. Nothing is remembered between batches and no
check is skipped: whatever the batch run cannot answer is scanned alone, as before."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_sync_now import fleet, md, plain_git, signing  # noqa: F401  (fleet is a fixture)
from test_sync_reclaim import settled, write_main

from reflect_kb import outbound

GITLEAKS = shutil.which("gitleaks") or str(Path("~/.local/bin/gitleaks").expanduser())
pytestmark = pytest.mark.skipif(not os.path.exists(GITLEAKS) or sys.platform == "win32", reason="needs gitleaks")

AWS = "aws_access_key_id = AKIA" + "Q3EGR7TZXW5LMNPB"
GH = "token = ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6R7s8"
KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA7bq3Zk9mJ1xV2c5\n-----END RSA PRIVATE KEY-----"


@pytest.fixture(autouse=True)
def with_gitleaks(monkeypatch):
    monkeypatch.setenv("PATH", os.environ["PATH"] + os.pathsep + str(Path(GITLEAKS).parent))


def note(i: int, extra: str = "", project: str = "p1") -> str:
    return f"---\nuid: U{i:07d}\ntitle: Note {i}\ncategory: patterns\nkey_insight: k\nproject: {project}\n---\n\nbody {i} " + "word " * 80 + f"\n{extra}\n"


def mixed_set(root: Path) -> list[Path]:
    """clean, a secret, a private span, an excluded project, too big, no frontmatter, a secret only in the body, a NUL byte."""
    docs = root / "documents"
    docs.mkdir(parents=True)
    files = {
        "clean-1": note(1), "clean-2": note(2), "secret-aws": note(3, AWS), "secret-gh": note(4, GH), "secret-key": note(5, KEY),
        "private": note(6, "<private>hidden " + AWS + "</private>"), "excluded": note(7, project="secretproj"),
        "too-big": note(8, "x" * (outbound.MAX_NOTE_BYTES + 10)), "plain": "no frontmatter at all\n", "nul": note(9, "a\x00b"),
        "clean-3": note(10, "café ☃"),
    }
    out = []
    for name, text in files.items():
        path = docs / f"{name}.md"
        path.write_text(text)
        out.append(path)
    return out


def test_the_batch_run_gives_the_verdict_of_a_single_run_for_every_text():
    texts = [note(i) for i in range(30)] + [note(100 + i, s) for i, s in enumerate((AWS, GH, KEY))] + ["", note(7, "a\x00b"), note(1), note(120, AWS + "\x00 tail"), "\x00" + note(121, GH)]
    single = {t: outbound.gitleaks_scan(t) for t in dict.fromkeys(texts)}
    assert outbound.gitleaks_scan_many(texts) == single
    assert single[texts[30]] is not None and single[texts[31]] is not None       # the secrets are really found


def test_a_mixed_set_has_the_same_decisions_batched_and_single(tmp_path):
    files = mixed_set(tmp_path)
    policy = outbound.Policy(frozenset({"secretproj"}), False)
    single = {p.name: outbound.gate(p, tmp_path, policy=policy) for p in files}
    scan = outbound.primed_scan(None, lambda collect: [outbound.gate(p, tmp_path, policy=policy, scan=collect) for p in files])
    assert isinstance(scan, outbound.BatchScan)
    batched = {p.name: outbound.gate(p, tmp_path, policy=policy, scan=scan) for p in files}
    for name in single:
        assert (batched[name].allowed, batched[name].reasons, batched[name].text) == (single[name].allowed, single[name].reasons, single[name].text), name
    assert single["clean-1.md"].allowed and single["clean-2.md"].allowed and single["clean-3.md"].allowed
    assert not single["secret-aws.md"].allowed and not single["secret-key.md"].allowed and not single["excluded.md"].allowed


def test_many_notes_cost_few_scanner_runs(tmp_path, monkeypatch):
    docs = tmp_path / "documents"
    docs.mkdir()
    files = []
    for i in range(60):
        p = docs / f"n-{i}.md"
        p.write_text(note(i))
        files.append(p)
    runs = []
    real = subprocess.run
    monkeypatch.setattr(outbound.subprocess, "run", lambda cmd, *a, **k: (runs.append(cmd[1]), real(cmd, *a, **k))[1])
    policy = outbound.Policy(frozenset(), False)
    scan = outbound.primed_scan(None, lambda collect: [outbound.gate(p, tmp_path, policy=policy, scan=collect) for p in files])
    decisions = [outbound.gate(p, tmp_path, policy=policy, scan=scan) for p in files]
    assert all(d.allowed for d in decisions)
    assert runs.count("dir") == 1 and runs.count("stdin") == 0, runs


def test_a_batch_run_that_fails_is_scanned_alone_and_nothing_is_cleared(monkeypatch):
    texts = [note(1), note(2, AWS), note(3, GH)]
    monkeypatch.setattr(outbound, "_scan_folder", lambda *a, **k: None)
    got = outbound.gitleaks_scan_many(texts)
    assert got == {t: outbound.gitleaks_scan(t) for t in texts}
    assert got[texts[1]] is not None and got[texts[2]] is not None


def test_a_finding_that_cannot_be_placed_sends_every_text_to_a_run_of_its_own(monkeypatch, tmp_path):
    texts = [note(1), note(2, AWS), note(3, GH)]
    real = subprocess.run

    def odd(cmd, *a, **k):
        done = real(cmd, *a, **k)
        if "dir" in cmd and done.returncode == 1:
            report = Path(cmd[cmd.index("--report-path") + 1])
            report.write_text('[{"File": "' + str(Path(cmd[2]) / "t000001.txt") + '"}, {"File": "somewhere/else.txt"}]')
        return done

    monkeypatch.setattr(outbound.subprocess, "run", odd)
    got = outbound.gitleaks_scan_many(texts)
    assert got[texts[0]] is None and got[texts[1]] is not None and got[texts[2]] is not None     # the one that was not placed is not cleared


def test_nothing_is_remembered_between_two_batches(monkeypatch):
    calls = []
    real = outbound.gitleaks_scan_many
    monkeypatch.setattr(outbound, "gitleaks_scan_many", lambda texts: (calls.append(1), real(texts))[1])
    for _ in range(2):
        scan = outbound.primed_scan(None, lambda collect: collect(note(1)))
        assert scan(note(1)) is None
    assert len(calls) == 2
    scan = outbound.primed_scan(None, lambda collect: collect(note(1)))
    assert scan(note(2, AWS)) is not None                                          # a text that was not in the batch is scanned alone


def test_a_scanner_given_by_the_caller_is_used_as_before():
    given = lambda text: "secret:fake" if "x" in text else None  # noqa: E731
    assert outbound.primed_scan(given, lambda collect: collect("x")) is given


def test_a_sync_takes_the_clean_notes_of_another_machine_and_drops_the_secret_one_with_one_scanner_run(fleet, monkeypatch):
    settled(fleet, "ab")
    monkeypatch.setenv("PATH", os.environ["PATH"] + os.pathsep + str(Path(GITLEAKS).parent))
    write_main(fleet, "a", rel="documents/clean-new.md", text=note(500))
    write_main(fleet, "a", rel="documents/leak-new.md", text=note(501, AWS))
    runs = []
    real = subprocess.run
    monkeypatch.setattr(outbound.subprocess, "run", lambda cmd, *a, **k: (runs.append(cmd[1]) if len(cmd) > 1 and "gitleaks" in str(cmd[0]) else None, real(cmd, *a, **k))[1])
    done = fleet.now("b")
    assert done.exit_code == 0, done.output
    repo = fleet.outbox_dir("b")
    assert "documents/clean-new.md" in plain_git(repo, "ls-tree", "-r", "--name-only", "HEAD")
    assert "documents/leak-new.md" not in plain_git(repo, "ls-tree", "-r", "--name-only", "HEAD")
    assert "AKIA" not in plain_git(repo, "grep", "-l", "AKIA", "HEAD", check=False)
    assert runs.count("dir") >= 1 and runs.count("stdin") <= 2, runs


# ---------------------------------------------------------------- a clean verdict needs proof that the text was read

TWILIO = "SK" + "a3f9c1e7b20d48a6951c3be7d04f82ac"
HEADS = [b"MZ", b"PK\x03\x04", b"%PDF-", b"{\\rtf", b"CWS", b"MSCF", b"!<arch>", b"SQLite format 3"]


@pytest.mark.parametrize("head", HEADS)
def test_a_text_with_an_odd_first_line_is_still_read(head):
    text = head.decode("latin-1") + "\n" + note(1, TWILIO)
    assert outbound.gitleaks_scan(text) == "secret:gitleaks"
    assert outbound.gitleaks_scan_many([text, note(2)]) == {text: "secret:gitleaks", note(2): None}


def padded_note(marker: str, at: int) -> str:
    raw = note(3)
    body_start = raw.index("\n---\n", 4) + 5
    pad = at - body_start
    assert pad > 0
    return raw[:body_start] + "a" * (pad - 1) + "\n" + marker + " " + TWILIO + "\n" + raw[body_start:]


@pytest.mark.parametrize(("marker", "at"), [("DICM", 128), ("ustar", 257)])
def test_a_note_with_a_marker_inside_it_goes_through_the_whole_gate_read(tmp_path, marker, at):
    docs = tmp_path / "documents"
    docs.mkdir()
    path = docs / "odd.md"
    path.write_text(padded_note(marker, at))
    assert path.read_bytes()[at : at + len(marker)] == marker.encode()
    policy = outbound.Policy(frozenset(), False)
    single = outbound.gate(path, tmp_path, policy=policy)
    scan = outbound.primed_scan(None, lambda collect: outbound.gate(path, tmp_path, policy=policy, scan=collect))
    batched = outbound.gate(path, tmp_path, policy=policy, scan=scan)
    assert not single.allowed and "secret:gitleaks" in single.reasons
    assert (batched.allowed, batched.reasons) == (single.allowed, single.reasons)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a user that file modes apply to")
def test_a_file_the_scanner_cannot_open_in_a_batch_is_not_called_clean(monkeypatch):
    texts = [note(1), note(2, TWILIO), note(3)]
    real = subprocess.run

    def unreadable(cmd, *a, **k):
        if "dir" in cmd:
            (Path(k["cwd"]) / "t000001.txt").chmod(0)
        return real(cmd, *a, **k)

    monkeypatch.setattr(outbound.subprocess, "run", unreadable)
    got = outbound.gitleaks_scan_many(texts)
    assert got[texts[1]] == "secret:gitleaks"                                  # read again on its own and found
    assert got[texts[0]] is None and got[texts[2]] is None


def test_a_scanner_that_reports_nothing_clears_nothing(monkeypatch):
    real = subprocess.run

    def silent(cmd, *a, **k):
        done = real(cmd, *a, **k)
        report = cmd[cmd.index("--report-path") + 1]
        Path(report).write_text("[]")
        return subprocess.CompletedProcess(cmd, 0, done.stdout, done.stderr)

    monkeypatch.setattr(outbound.subprocess, "run", silent)
    texts = [note(1), note(2, TWILIO)]
    assert outbound.gitleaks_scan(texts[1]) == "scan_error:gitleaks"
    assert outbound.gitleaks_scan_many(texts) == {t: "scan_error:gitleaks" for t in texts}


def test_a_report_without_the_proof_is_not_clean(monkeypatch):
    real = subprocess.run

    def empty_report(cmd, *a, **k):
        done = real(cmd, *a, **k)
        Path(cmd[cmd.index("--report-path") + 1]).write_text("[]")
        return subprocess.CompletedProcess(cmd, 1, done.stdout, done.stderr)

    monkeypatch.setattr(outbound.subprocess, "run", empty_report)
    assert outbound.gitleaks_scan(note(1)) == "scan_error:gitleaks"
    assert outbound.gitleaks_scan_many([note(1), note(2)]) == {note(1): "scan_error:gitleaks", note(2): "scan_error:gitleaks"}


def test_a_text_that_ends_like_an_assignment_is_not_held_for_it():
    texts = [note(1) + "api_key:", note(2) + "the secret_token =", note(3) + "password", note(4)]
    assert all(outbound.gitleaks_scan(t) is None for t in texts)
    assert outbound.gitleaks_scan_many(texts) == {t: None for t in texts}


def test_every_mark_has_enough_variety_and_is_found():
    marks = [outbound._new_mark() for _ in range(3000)]
    assert all(len(set(m[4:])) >= 11 for m in marks)
    assert len(set(marks)) == 3000
    texts = [f"x {m}\n" for m in marks[:60]]
    assert all(v == "secret:gitleaks" for v in outbound.gitleaks_scan_many(texts).values())    # each one is found by itself


def test_a_batch_in_a_folder_the_scanner_would_skip_by_name_is_still_one_run(tmp_path, monkeypatch):
    odd = tmp_path / "node_modules" / "vendor"
    odd.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(odd))
    monkeypatch.setattr(outbound.tempfile, "tempdir", None)
    runs = []
    real = subprocess.run
    monkeypatch.setattr(outbound.subprocess, "run", lambda cmd, *a, **k: (runs.append(cmd[1]), real(cmd, *a, **k))[1])
    texts = [note(i) for i in range(20)] + [note(99, TWILIO)]
    got = outbound.gitleaks_scan_many(texts)
    assert got[texts[-1]] == "secret:gitleaks" and got[texts[0]] is None
    assert runs == ["dir"], runs


# ---------------------------------------------------------------- sync check and a stricter policy scan in batches too

def gitleaks_runs(monkeypatch) -> list[str]:
    runs: list[str] = []
    real = subprocess.run
    monkeypatch.setattr(outbound.subprocess, "run", lambda cmd, *a, **k: (runs.append(cmd[1]) if len(cmd) > 1 and "gitleaks" in str(cmd[0]) else None, real(cmd, *a, **k))[1])
    return runs


def test_sync_check_gives_the_report_of_single_runs_with_one_scanner_run_for_many_notes(tmp_path, monkeypatch):
    mixed_set(tmp_path)
    for i in range(40):
        (tmp_path / "documents" / f"more-{i}.md").write_text(note(200 + i))
    policy = outbound.Policy(frozenset({"secretproj"}), False)
    single = outbound.scan_kb(tmp_path, policy=policy, scan=outbound.gitleaks_scan)
    runs = gitleaks_runs(monkeypatch)
    batched = outbound.scan_kb(tmp_path, policy=policy)
    assert batched == single
    assert single["notes"]["held"] >= 4                                # the secrets and the excluded note are really held
    assert runs.count("dir") == 1 and runs.count("stdin") <= 2, runs   # only the texts a batch cannot carry run alone


def test_a_stricter_policy_judges_the_notes_of_another_machine_with_one_scanner_run(fleet, monkeypatch):
    from test_sync_now import exclude

    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    for i in range(12):
        fleet.add("a", f"Shared {i}", body=f"body {i} " + "word " * 40, project="secretproj" if i < 3 else "p1")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    mine = md(fleet, "a")
    assert len(mine) == 12 and all(rel in fleet.tracked("b") for rel in mine)
    exclude(fleet, "b", "secretproj")
    monkeypatch.setenv("PATH", os.environ["PATH"] + os.pathsep + str(Path(GITLEAKS).parent))
    runs = gitleaks_runs(monkeypatch)
    assert fleet.now("b").exit_code == 0
    held = [rel for rel in mine if rel not in fleet.tracked("b")]
    assert len(held) == 3                                              # the same notes leave as with one run each
    assert all(rel in fleet.hub_files() for rel in mine)               # main keeps them: another machine's notes
    assert runs.count("dir") >= 1 and runs.count("stdin") <= 2, runs


def test_sync_check_judges_in_groups_with_the_same_report(tmp_path, monkeypatch):
    mixed_set(tmp_path)
    for i in range(20):
        (tmp_path / "documents" / f"more-{i}.md").write_text(note(300 + i))
        (tmp_path / "documents" / f"more-{i}.entities.yaml").write_text(f"entities:\n  - name: e{i}\n")
    (tmp_path / "documents" / "alone.entities.yaml").write_text("entities:\n  - name: alone\n")   # a sidecar without its note
    policy = outbound.Policy(frozenset({"secretproj"}), False)
    single = outbound.scan_kb(tmp_path, policy=policy, scan=outbound.gitleaks_scan)
    monkeypatch.setattr(outbound, "SCAN_GROUP", 7)
    runs = gitleaks_runs(monkeypatch)
    assert outbound.scan_kb(tmp_path, policy=policy) == single
    assert runs.count("dir") == 5 and runs.count("stdin") <= 2, runs   # 31 notes in groups of 7: one run per group


def test_a_stricter_policy_judges_in_groups_and_holds_the_same_notes(fleet, monkeypatch):
    from test_sync_now import exclude

    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    for i in range(12):
        fleet.add("a", f"Grouped {i}", body=f"body {i} " + "word " * 40, project="secretproj" if i % 4 == 0 else "p1")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    mine = md(fleet, "a")
    exclude(fleet, "b", "secretproj")
    monkeypatch.setenv("PATH", os.environ["PATH"] + os.pathsep + str(Path(GITLEAKS).parent))
    monkeypatch.setattr(outbound, "SCAN_GROUP", 5)
    runs = gitleaks_runs(monkeypatch)
    assert fleet.now("b").exit_code == 0
    assert len([rel for rel in mine if rel not in fleet.tracked("b")]) == 3
    assert runs.count("dir") == 3 and runs.count("stdin") <= 2, runs   # 12 notes in groups of 5


def test_sidecars_without_a_note_are_judged_in_groups_of_their_own(tmp_path, monkeypatch):
    docs = tmp_path / "documents"
    docs.mkdir()
    for i in range(10):
        (docs / f"gone-{i}.entities.yaml").write_text(f"entities:\n  - name: e{i}\n")
    (docs / "leak.entities.yaml").write_text("entities:\n  - name: '" + GH + "'\n")
    policy = outbound.Policy(frozenset(), False)
    single = outbound.scan_kb(tmp_path, policy=policy, scan=outbound.gitleaks_scan)
    monkeypatch.setattr(outbound, "SCAN_GROUP", 4)
    primed: list[int] = []
    real = outbound.BatchScan.prime
    monkeypatch.setattr(outbound.BatchScan, "prime", lambda self, texts: (primed.append(len(list(texts))), real(self, texts))[1])
    assert outbound.scan_kb(tmp_path, policy=policy) == single
    assert len(primed) == 3                                            # 11 lone sidecars in groups of 4
