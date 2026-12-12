"""Release-time marketplace pinning, exercised without touching a remote marketplace."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="release pinning needs jq")


def _entry(name, repo="stevengonsalvez/ainb-reflect-memory", ref="v5.2.5", **extra):
    return {"name": name, "source": {"source": "github", "repo": repo, "path": "plugin", "ref": ref}, **extra}


def _pin(entries, ref="v5.2.6", force=False):
    workflow = WORKFLOW.read_text()
    start = workflow.index("            ([.plugins[] | select(.name == $name or .name == $old)]) as $managed |")
    end = workflow.index("\n          ' \"$FILE\"", start)
    program = workflow[start:end]
    return subprocess.run(
        ["jq", "--arg", "name", "plugly-memory", "--arg", "old", "reflect",
         "--arg", "repo", "stevengonsalvez/plugly-memory", "--arg", "ref", ref,
         "--argjson", "force", "true" if force else "false", program],
        input=json.dumps({"plugins": entries}), text=True, capture_output=True, check=False,
    )


def _by_name(result):
    assert result.returncode == 0, result.stderr
    return {entry["name"]: entry for entry in json.loads(result.stdout)["plugins"]}


PINNED = {"source": "github", "repo": "stevengonsalvez/plugly-memory", "path": "plugin", "ref": "v5.2.6"}


@needs_jq
@pytest.mark.parametrize("present", [["reflect"], ["plugly-memory"], ["reflect", "plugly-memory"]])
def test_both_identities_end_up_pinned_to_the_same_tag(present):
    plugins = _by_name(_pin([_entry(name) for name in present] + [_entry("unrelated")]))
    assert plugins["plugly-memory"]["source"] == PINNED
    assert plugins["reflect"]["source"] == PINNED          # existing reflect@ installs keep updating
    assert plugins["unrelated"]["source"]["ref"] == "v5.2.5"


@needs_jq
def test_the_added_identity_copies_the_existing_entry_but_keeps_its_own_name():
    plugins = _by_name(_pin([_entry("reflect", description="legacy text", strict=False)]))
    assert plugins["plugly-memory"]["description"] == "legacy text"
    assert plugins["plugly-memory"]["name"] == "plugly-memory"


@needs_jq
def test_no_renames_key_is_written():
    result = _pin([_entry("reflect")])
    assert "renames" not in json.loads(result.stdout)


@needs_jq
@pytest.mark.parametrize("entries", [[], [_entry("reflect"), _entry("reflect")], [{"name": "reflect", "source": "./plugin"}]])
def test_pinning_rejects_missing_duplicate_or_unpinnable_entries(entries):
    assert _pin(entries).returncode != 0


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def test_propagation_is_a_separate_job_that_runs_even_when_the_tag_already_exists():
    jobs = _workflow()["jobs"]
    propagate = jobs["propagate"]
    assert propagate["needs"] == "release"
    # not gated on a new tag having been cut: a rerun after a failure must still propagate
    assert "release == 'true'" not in propagate["if"]
    assert "needs.release.result == 'success'" in propagate["if"]
    assert jobs["release"]["outputs"]["tag"]
    release_steps = " ".join(step.get("name", "") for step in jobs["release"]["steps"])
    assert "marketplace" not in release_steps.lower()


def test_propagation_waits_for_the_renamed_repository_before_any_write():
    steps = [step.get("name", "") for step in _workflow()["jobs"]["propagate"]["steps"]]
    verify = next(i for i, name in enumerate(steps) if "renamed repository answers" in name)
    checkout = next(i for i, name in enumerate(steps) if name.startswith("Checkout marketplace"))
    push = next(i for i, name in enumerate(steps) if "push" in name.lower())
    assert verify < checkout < push
    run = _workflow()["jobs"]["propagate"]["steps"][verify]["run"]
    assert "git/ref/tags/" in run and "exit 1" in run


@needs_jq
@pytest.mark.parametrize("present_ref,new_ref,allowed", [
    ("v5.3.0", "v5.2.6", False),        # an older run replayed after a newer propagation
    ("v5.2.10", "v5.2.9", False),       # numeric, not lexical, comparison
    ("v5.2.6", "v5.2.6", True),         # same tag is an idempotent retry
    ("v5.2.5", "v5.2.6", True),
    ("v5.9.9", "v6.0.0", True),
    ("v5.2.6", "v5.2.6-rc.1", False),   # a prerelease is older than its release
    ("v5.2.6-rc.1", "v5.2.6", True),
    ("v5.2.6-rc.10", "v5.2.6-rc.9", False),   # numeric identifiers compare as numbers
    ("v5.2.6-rc.2", "v5.2.6-rc.10", True),
    ("v5.2.6-beta.1", "v5.2.6-rc.1", True),   # alphanumeric identifiers compare lexically
    ("v5.2.6-rc.1", "v5.2.6-rc", False),      # a shorter prefix is older
    ("v5.2.6+build7", "v5.2.6+build3", True),  # build metadata never orders
    ("v5.3.0-rc.1", "v5.2.9", False),         # a newer core still wins over a prerelease label
    ("v9007199254740993.0.0", "v9007199254740992.0.0", False),            # past 2^53: floats would call these equal
    ("v1.9007199254740992.0", "v1.9007199254740993.0", True),
    ("v1.0.0-rc.9007199254740993", "v1.0.0-rc.9007199254740992", False),  # prerelease numbers too
    ("v1.0.0-rc.9007199254740992", "v1.0.0-rc.9007199254740993", True),
    ("v1.0.0-rc.99", "v1.0.0-rc.100", True),                              # more digits is larger
    ("v1.0.0-rc.007", "v1.0.0-rc.7", True),                               # leading zeros are not significant
])
def test_an_older_pin_never_replaces_a_newer_one_unless_forced(present_ref, new_ref, allowed):
    entries = [_entry("reflect", ref=present_ref), _entry("plugly-memory", ref=present_ref)]
    assert (_pin(entries, ref=new_ref).returncode == 0) is allowed
    if not allowed:
        forced = _by_name(_pin(entries, ref=new_ref, force=True))
        assert forced["reflect"]["source"]["ref"] == new_ref


def test_the_commit_step_skips_only_an_empty_staged_diff():
    run = next(step["run"] for step in _workflow()["jobs"]["propagate"]["steps"] if "Pin both" in step.get("name", ""))
    assert "git diff --cached --quiet" in run
    assert 'git commit -m' in run and '|| { echo "no change"' not in run     # a failed commit must fail the job
    assert "force_pin" in WORKFLOW.read_text()                                    # the manual override exists
