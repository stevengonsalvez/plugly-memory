"""Index the notes that arrive from other machines (slice 3b, part 2b): add, edit, remove, tombstone, held back."""

from __future__ import annotations

import json
import shutil
import sys

import pytest
import yaml
from test_reindex_health import FakeEngine, indexed_keys, key_of
from test_sync_now import Fleet, fleet, md, plain_git, two_machines  # noqa: F401  (fleet is a fixture)

from reflect_kb import outbox, outbox_index, outbox_sync

pytestmark = pytest.mark.skipif(shutil.which("git") is None or sys.platform == "win32", reason="needs git and sh")


class Kit(outbox_index.Kit):
    pass


def _empty_index(live):
    live.mkdir(parents=True, exist_ok=True)
    (live / "kv_store_full_docs.json").write_text("{}")


def edit_as(fleet, name, rel, fn):
    """A raw edit committed the way machine <name> would commit it (its host id is the author)."""
    repo = fleet.outbox_dir(name)
    path = repo / rel
    path.write_text(fn(path.read_text()))
    plain_git(repo, "add", "-A")
    plain_git(repo, "-c", f"user.email=host-{host_of(fleet, name)}@reflect-sync.invalid", "commit", "-q", "-m", "raw edit")


@pytest.fixture(autouse=True)
def _fake_engine(monkeypatch):
    FakeEngine.batches.clear()
    FakeEngine.seen.clear()
    FakeEngine.on_batch = None
    kit = outbox_index.Kit(make_engine=FakeEngine, indexed_keys=indexed_keys, doc_key=key_of,
                           prepare_local=lambda d: (d["_full_content"], None), clear=_empty_index)
    monkeypatch.setattr(outbox_index, "real_kit", lambda: kit)


def update(fleet, name, **kw):
    fleet.use(name)
    return outbox_index.update_index(fleet.kb(name), local_docs=[], **kw)


def indexed_texts(fleet, name) -> list[str]:
    live = fleet.kb(name) / "nano_graphrag_cache"
    return sorted(indexed_keys(live))


def host_of(fleet, name) -> str:
    return (fleet.state(name) / "sync" / "host-id").read_text().strip()


def synced_pair(fleet):
    two_machines(fleet)
    fleet.add("a", "From a", body="alpha text")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    (rel,) = md(fleet, "a")
    return rel


def test_a_note_from_another_machine_is_indexed_with_its_source_and_marked_as_a_shared_copy(fleet):
    rel = synced_pair(fleet)
    result = update(fleet, "b")
    assert result.indexed == 1 and result.complete
    (key,) = indexed_texts(fleet, "b")
    text = key[len("doc-"):]
    fm = yaml.safe_load(text.split("---")[1])
    assert fm["source_host"] == host_of(fleet, "a") and fm["shared_copy"] is True
    assert "alpha text" in text
    assert (fleet.outbox_dir("b") / rel).read_text() != text               # the outbox copy itself is not rewritten


def test_this_machines_own_notes_and_an_idle_update_add_nothing(fleet):
    synced_pair(fleet)
    fleet.add("b", "From b")                                                # b's own note: indexed as a local doc, not here
    assert fleet.now("b").exit_code == 0
    assert update(fleet, "b").indexed == 1
    FakeEngine.batches.clear()
    again = update(fleet, "b")
    assert again.indexed == 0 and FakeEngine.batches == []
    assert len(indexed_texts(fleet, "b")) == 1


def test_a_forged_source_marker_in_the_text_is_replaced(fleet):
    rel = synced_pair(fleet)
    edit_as(fleet, "a", rel, lambda t: t.replace("---\n", "---\nsource_host: deadbeefdeadbeef\nshared_copy: false\n", 1))
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    update(fleet, "b")
    text = indexed_texts(fleet, "b")[0][len("doc-"):]
    fm = yaml.safe_load(text.split("---")[1])
    assert fm["source_host"] == host_of(fleet, "a") and fm["shared_copy"] is True
    assert text.count("source_host") == 1


def test_an_edited_note_leaves_the_index_with_its_old_text(fleet):
    rel = synced_pair(fleet)
    assert update(fleet, "b").indexed == 1
    edit_as(fleet, "a", rel, lambda t: t.replace("alpha text", "beta text"))
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    result = update(fleet, "b")
    assert result.rebuilt is True
    keys = indexed_texts(fleet, "b")
    assert len(keys) == 1 and "beta text" in keys[0] and "alpha text" not in keys[0]


def test_a_note_removed_on_main_leaves_the_index(fleet):
    rel = synced_pair(fleet)
    assert update(fleet, "b").indexed == 1
    for path in [p for p in fleet.tracked("a") if p.startswith(rel[: -len(".md")])]:
        plain_git(fleet.outbox_dir("a"), "rm", "-q", "--", path)
    plain_git(fleet.outbox_dir("a"), "commit", "-q", "-m", "removed")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert update(fleet, "b").rebuilt is True
    assert indexed_texts(fleet, "b") == []


def test_a_retired_note_leaves_the_index(fleet):
    rel = synced_pair(fleet)
    assert update(fleet, "b").indexed == 1
    edit_as(fleet, "a", rel, lambda t: t.replace("---\n", "---\nstatus: retired\n", 1))
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert update(fleet, "b").rebuilt is True
    assert indexed_texts(fleet, "b") == []


def test_a_note_held_back_here_is_never_indexed_here(fleet):
    fleet.make("a")
    fleet.make("b", exclude="secretproj")
    for n in "ab":
        fleet.init(n)
    fleet.add("a", "Held", project="secretproj")
    fleet.add("a", "Open")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    update(fleet, "b")
    texts = " ".join(indexed_texts(fleet, "b"))
    assert "title: Open" in texts and "Held" not in texts
    assert fleet.status("b")["sync"]["dropped"] >= 1                        # it is held back, and stays out of the index


def test_a_stricter_policy_later_takes_an_indexed_note_out_of_the_index(fleet):
    for n in "ab":
        fleet.make(n)
        fleet.init(n)
    fleet.add("a", "Keep me", project="secretproj")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert update(fleet, "b").indexed == 1
    (fleet.state("b") / "reflect.toml").write_text(
        '[sync]\nenabled = true\nallow_without_gitleaks = true\nexclude_projects = ["secretproj"]\n')
    assert fleet.sync("b", "policy", "--refresh").exit_code == 0
    assert fleet.now("b").exit_code == 0
    assert update(fleet, "b").rebuilt is True
    assert indexed_texts(fleet, "b") == []


def test_a_time_budget_stops_the_update_and_keeps_the_record_of_what_is_indexed(fleet):
    synced_pair(fleet)
    result = update(fleet, "b", max_seconds=1e-9)
    assert result.complete is False
    tracked = json.loads((fleet.state("b") / "sync" / "incoming-indexed.json").read_text())
    assert len(tracked) == 1                                                   # written before the run, so it is never behind the index


def test_sync_now_can_update_the_index_and_reports_counts_only(fleet):
    synced_pair(fleet)
    fleet.use("b")
    result = fleet.sync("b", "now", "--reindex")
    assert result.exit_code == 0, result.output
    assert "index: 1 added" in result.output and "title:" not in result.output
    assert len(indexed_texts(fleet, "b")) == 1


def test_the_source_of_a_note_is_the_machine_that_wrote_it_not_the_one_that_merged_it(fleet):
    rel = synced_pair(fleet)
    for n in "c":
        fleet.make(n)
        fleet.init(n)
    assert fleet.now("c").exit_code == 0                                     # c merges through the hub: a's commit stays
    fleet.use("c")
    docs = outbox_index.incoming_docs(outbox.outbox_repo(), fleet.kb("c"))
    assert [d["_source_host"] for d in docs] == [host_of(fleet, "a")]


def test_reflect_reindex_covers_the_notes_from_other_machines_too(fleet):
    from click.testing import CliRunner

    from reflect_kb.cli.learnings_cli import cli

    synced_pair(fleet)
    fleet.use("b")
    result = CliRunner().invoke(cli, ["reindex"])
    assert result.exit_code == 0, result.output
    assert "Indexed 1 new documents" in result.output
    assert len(indexed_texts(fleet, "b")) == 1
    forced = CliRunner().invoke(cli, ["reindex", "--force"])                  # a forced rebuild keeps them
    assert forced.exit_code == 0 and len(indexed_texts(fleet, "b")) == 1


# ================================================================ round 2: the label cannot be removed, the record cannot be lost


def test_quoted_keys_cannot_take_the_label_off(fleet):
    rel = synced_pair(fleet)
    edit_as(fleet, "a", rel, lambda t: t.replace("\n---\n", '\n"shared_copy": false\n"source_host": ""\n---\n', 1))
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    update(fleet, "b")
    keys = indexed_texts(fleet, "b")
    assert keys
    fm = yaml.safe_load(keys[0][len("doc-"):].split("---")[1])
    assert fm["shared_copy"] is True and fm["source_host"] == host_of(fleet, "a")


def test_a_note_whose_label_cannot_be_checked_is_not_indexed(fleet, monkeypatch):
    # the sender is a machine without the check before a push: this test is about what the receiver does
    monkeypatch.setattr(outbox_sync, "_judge_new_content", lambda *a, **k: {})
    rel = synced_pair(fleet)
    edit_as(fleet, "a", rel, lambda t: t.replace("\n---\n", "\nsource_host: x\nsource_host: y\n---\n", 1))   # repeated key
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    update(fleet, "b")
    assert indexed_texts(fleet, "b") == []


def test_a_lost_record_of_what_was_indexed_means_a_rebuild_so_a_retired_note_leaves(fleet):
    rel = synced_pair(fleet)
    fleet.add("a", "Second", body="gamma")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert update(fleet, "b").indexed == 2
    (fleet.state("b") / "sync" / outbox_index.TRACKED).unlink()                   # the file is lost
    edit_as(fleet, "a", rel, lambda t: t.replace("---\n", "---\nstatus: retired\n", 1))
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    assert update(fleet, "b").rebuilt is True
    assert not any("alpha text" in k for k in indexed_texts(fleet, "b"))


def test_a_run_that_stopped_early_does_not_hide_what_it_already_indexed(fleet):
    rel = synced_pair(fleet)
    fleet.add("a", "Second", body="gamma")
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0

    def stop_after_the_first_batch(n, cache):
        raise KeyboardInterrupt

    FakeEngine.on_batch = stop_after_the_first_batch
    try:
        update(fleet, "b", batch_size=1)
    except BaseException:
        pass
    FakeEngine.on_batch = None
    tracked = json.loads((fleet.state("b") / "sync" / outbox_index.TRACKED).read_text())
    assert len(tracked) == 2                                                       # written before the run, a superset of what it did
    edit_as(fleet, "a", rel, lambda t: t.replace("---\n", "---\nstatus: retired\n", 1))
    assert fleet.now("a").exit_code == 0 and fleet.now("b").exit_code == 0
    update(fleet, "b")
    assert not any("alpha text" in k for k in indexed_texts(fleet, "b"))
