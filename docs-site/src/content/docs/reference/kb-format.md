---
title: KB on-disk format
description: Directory layout, learning note frontmatter, entity sidecars, ids, and archive and supersession semantics of the plugly-memory knowledge base.
sidebar:
  order: 4
---

The KB is plain files. One markdown note per learning, an optional `.entities.yaml` sidecar beside it, and derived indexes next to them. Ranking state lives in SQLite, never in the notes. Everything on this page is read from the code on `main`; the [OKF profile](/plugly-memory/reference/okf-profile/) (not merged) is documented separately.

## Layout

```
~/.learnings/                         KB root (git repo after `plugly-memory init`)
├── documents/
│   ├── <doc-id>.md                   learning note (frontmatter + body)
│   ├── <doc-id>.entities.yaml        entity sidecar (optional, same stem)
│   └── memories/<project>/           archived raw originals from /plugly-memory:ingest
├── archived/                         soft-archived notes (plugly-memory serve)
├── review-queue/<slug>.yaml          LOW-confidence pointers (never indexed)
├── nano_graphrag_cache/              derived graph + vector index (gitignored)
├── shards/<project>/                 per-project KB: documents/ + nano_graphrag_cache/
│   └── branches/<branch>/            per-branch sub-shard (`/` becomes `__`)
└── .memory-ingest-log.yaml           content hashes already ingested

~/.reflect/
├── reflect.db                        SQLite: ledger, signals, history (not in git)
└── episodes/ep-<date>-<time>.md      session episode notes
```

| Location | Written by | Notes |
|---|---|---|
| `documents/*.md` | `plugly-memory add`, drain, hooks, fleet import | The corpus. `plugly-memory add` copies a note here under a generated id. |
| `documents/<stem>.entities.yaml` | `plugly-memory add --entities`, drain, heuristic extractor | Same stem as the note. Moved and archived together with it. |
| `archived/` | `plugly-memory serve` archive | Note and sidecar move as a pair; restore moves them back. |
| `review-queue/` | `write_flow` (LOW, or no team KB) | Pointer YAML: `slug, title, source, confidence, category, tags, created, queued_at`. |
| `nano_graphrag_cache/` | `plugly-memory add`, `plugly-memory reindex` | Derived. Rebuild with `plugly-memory reindex`. `plugly-memory init` gitignores it. |
| `shards/` | recall scoping | Recall reads the current project or branch shard first, `--global` pools everything. |
| `reflect.db` | `reflect_db.py` | Path from `storage.db_path` in `reflect.toml` (default `~/.reflect/reflect.db`). |
| `<artifacts_dir>/<category>/<slug>.md` | `/plugly-memory` skill | Project-scoped notes. `storage.artifacts_dir` defaults to `docs/solutions`. Updates append to `<slug>.history.yaml`. |

Overrides:

| Variable | Effect |
|---|---|
| `GLOBAL_LEARNINGS_PATH` | Replaces `~/.learnings` as the KB root for the CLI and recall. |
| `REFLECT_LEARNINGS_DIR` | Directory the mini-learning and permission hooks write to (default `~/.learnings/documents`). Hooks get it from the Claude settings `env`; a CLI shell may not have it, so the hooks and `plugly-memory` can point at different directories. Set it in both places, or leave it unset. |

:::note
`plugly-memory init` creates `documents/` and `nano_graphrag_cache/`, runs `git init`, and writes an allow-first `.gitignore` that keeps everything except notes and sidecars out of git (the index, the DB, the `.notes-write.lock` write lock, raw originals and the rest), described under [What leaves the machine](#what-leaves-the-machine). An existing KB's `.gitignore` is not rewritten; add the lines by hand. Notes are meant to be committed; the index is not.
:::

## Ids and file names

One note can carry up to three names, and they are not the same string.

| Writer | File name in `documents/` | `id` in frontmatter |
|---|---|---|
| `plugly-memory add` (new note) | `<slug>-<uid8>.md`: slug = lowercased title, alphanumerics and single hyphens, max 50 chars; `uid8` = last 8 chars of the note's `uid`, lowercase | whatever the source note carries |
| Drain single-shot writer | as above (it indexes through `plugly-memory add --force`) | `lrn-<slug>-<hash6>`: slug max 60 chars; `hash6` = `sha1(title + rule)[:6]` |
| Mini-learning hook | `lrn-mini-<unix-ts>-<session8>-<uid8>.md` | `lrn-mini-<unix-ts>-<session8>` |
| Permission-reply hook | `lrn-perm-<unix-ts>-<session8>-<uid8>.md` | `lrn-perm-<unix-ts>-<session8>` |
| Fleet importer | `<slug>-<uid8>.md` | `name:` carries the file stem (no `id:`) |

Notes written before `uid` existed keep their file names (`<slug>-<hash6>.md`); a name never changes.

### `uid`: the identity of a note

Every write path puts a `uid` in frontmatter: a ULID (26 characters, Crockford base32, first 48 bits the creation time in ms) minted once and never changed. The file name is a label; the `uid` is the identity.

- **An edit rewrites the same file.** Adding a note that is already in `documents/` edits it where it lives. A file from elsewhere updates an existing note only through that note's exact `uid`; a match by the old shared `id`, the pre-`uid` file name or the same text needs `--force`, and several notes with one `id` are refused even then. Several notes carrying one `uid` are refused too, and so is an in-place add of any file but the note when another file carries its uid (a copy, a sync-conflict copy, a template, a hard link, which a replace would leave behind as a second carrier). The note is the file named `<slug>-<uid8>.md`: adding it passes, with a warning naming the other carriers; adding a copy is refused, naming the note and telling you to remove the uid line from the copy. For notes with an older name the engine cannot tell which carrier is the note, so every carrier is named and the add is refused until the copies lose their uid line. A replace always compares the target's bytes right before it, recomputed for the target found on the current attempt, and a target that cannot be read is not overwritten. An overwrite that cannot end with the destination's own uid in the stored bytes is refused (an overwrite never erases a uid the note already has; a note that has no uid line at all and cannot take one is stored as it is, with a warning to run `migrate-ids`, and `--porcelain` reports nothing for it), and an in-place add whose file changed while it waited for the lock is refused, not overwritten with the stale snapshot. A symlink is never a target, also by its pre-`uid` name. A `superseded_by` link is never followed to pick the note. A new `<slug>-<uid8>.md` is made only when nothing matches, and it appears whole or not at all (written aside and synced, then published with a hard link that never replaces anything; on a filesystem without hard links the add fails instead). What `add` parses is exactly what it stores (the file is read once). Symlinked notes in `documents/` are never rewritten (that would turn the link into a plain file): lookups and the migration skip them and the migration reports how many.
- **A tombstone keeps the file.** Retiring or superseding a note writes `status: retired`, or `status: superseded` plus `superseded_by: <uid of the live note>`, into its frontmatter. No file is deleted. Recall skips tombstoned notes. An `add` edit keeps a tombstone the source does not carry.
- **A retirement is not lost, and it hits one note.** The DB writes the retirement request into `note_tombstone_pending` in the same transaction as the retirement, then writes the note, then clears the request only if it is still the same one. The request, the learning's status and the note are read inside one lock plus one database write transaction, so an approval cannot slip in between the check and the write, and the folder is synced after the rename before the request is cleared. A note that an editor saved between the last read and the replace is not overwritten and the retirement stays pending. A kill at any point loses nothing. Only the note whose exact `uid` is known for the learning is tombstoned: the note at its `artifact_path` (inside the selected notes folder, a regular file, carrying the learning's id and a `uid`; when the row names it by an old id or hash, exactly one note in the folder may carry that id, and the `uid` found when the retirement was recorded must still be the one at the path), or the note whose `uid` is the learning's `content_hash` (the drain records the uid and path of the first valid `reflect add --porcelain` line, which must name a note inside the KB's `documents/` that carries that uid, and fails loudly when it cannot; once per run, before the cascade records any chunk hash or slices a transcript (with the cascade off too, and the extractor then does not probe again), it checks that the engine can be run, has `--porcelain` and writes into the folder the drain looks in (`GLOBAL_LEARNINGS_PATH` for the engine, `REFLECT_LEARNINGS_DIR` first for the drain), and otherwise stops the run with the queue left intact and no retry charged (run `uv tool upgrade plugly-memory`, or point both at one folder); a probe that times out is retried later; the stored path is the resolved note; it never falls back to the legacy id; a uid carried by two notes stays pending, also through `artifact_path`). Copies sharing the old `id` are not touched, `superseded_by` is not followed, and no `uid` is minted for the replacing note. Anything else stays pending and is listed (`python plugin/scripts/note_lifecycle.py pending`): no note of a known uid, a note that has no uid yet (run `migrate-ids`), a note whose keys cannot be read with certainty, a folder that is missing or cannot be listed, a failed write, or a busy notes lock. A pending row acts only on the folder it was made for and that is the current one (stored as an absolute path); one that came with a restored or copied database for another folder is set aside, never written to, until the owner runs `pending --rebind`. A pending row that found no note of a known uid is not looked at again (no folder read, no lock) until the folder changes; `pending --retry` forces a look and `pending --drop <learning id>` gives the retirement up. A learning that was approved again before its pending write ran gets no tombstone and its row is cleared. If the request cannot be written into the DB, the retirement itself is rolled back.
- **reflect.db follows the notes.** The notes carry the lifecycle; the DB keeps the volatile counters. `kb_import` re-derives the restored DB's lifecycle from the notes, and `python plugin/scripts/note_lifecycle.py rebuild` does the same on demand. A DB-only retirement from before tombstones existed is never undone.

Known limit: the graph index does not drop the old text of an edited note until `plugly-memory reindex --force` (incremental reindex with deletes is a later slice).

Resolution rules in the readers:

- Recall: `id`, else `name`, else `?`.
- `plugly-memory serve`: `id`, else the file stem.
- Because the hash covers the body, same title and same body is idempotent (re-add overwrites), same title and different body yields a distinct file. A non-TTY `plugly-memory add` onto an existing file exits 2 unless `--force` is passed.
- The sidecar `document_id` for drain output is the note's `lrn-` id, not the file stem.

## Learning note

A note is `---`-fenced YAML frontmatter followed by a markdown body. The body convention is `## Problem`, `## Solution`, `## Anti-Pattern`, `## Context`; no reader requires it.

```markdown
---
type: learning
id: lrn-pool-timeout-on-cold-start-a1b2c3
created: 2026-03-04T09:12:00Z
updated: 2026-03-04T09:12:00Z
scope: global
confidence: high
confidence_num: 0.85
learning_type: bug-fix
discovery_tokens: 14200
title: "Pool timeout on cold start"
tags: ["postgres", "pooling"]
symptoms:
  - "TimeoutError: QueuePool limit of size 5 overflow 10 reached"
key_insight: "Warm the pool before the first request burst."
problem: "First requests after deploy time out."
root_cause: "The pool opens connections lazily under load."
fix: "Open min_size connections during startup."
rule: "Prefill connection pools in the startup hook."
category: "debugging"
entities: ["sqlalchemy", "QueuePool"]
causal_relations:
  - source: "lazy pool init"
    target: "cold start timeout"
    type: caused_by
links: []
source_episodes: [ep-20260304-091200]
superseded_by: null
forget_after: null
provenance:
  source_tool: "claude"
  source_path: "/path/to/transcript.jsonl"
  content_hash: "9f2c..."
  detected_at: 2026-03-04T09:12:00Z
  source_memory_ids: [ep-20260304-091200]
  proof_count: 1
---

## Problem
...
```

The example is invented. The field set mirrors `plugin/assets/learning_template.md`.

### Frontmatter fields

"Required" depends on who is asking, see the next table.

| Field | Type | Req | Meaning |
|---|---|---|---|
| `type` | string | no | `learning` (also `observation`, `episode`). Recall does not read it; `plugly-memory serve` falls back to it for a type label. |
| `uid` | ULID string | no | Stable identity of the note, written by every writer; see [`uid`](#uid-the-identity-of-a-note). Notes written before it existed gain one from `plugly-memory migrate-ids`. |
| `id` | string | no | Legacy id, see [Ids](#ids-and-file-names). Kept for compatibility. |
| `status` | string | no | `draft`, `stable`, `deprecated`; tombstones are `superseded` and `retired`. Absent means stable. |
| `created` | ISO timestamp | schema | Capture time. Templates and the drain write a full timestamp. |
| `updated` | ISO timestamp | no | Real content edits only. Ranking never touches it. |
| `scope` | string | no | Free text. The drain writes `global`; `plugly-memory serve` shows `unscoped` when absent. |
| `confidence` | `high` \| `medium` \| `low` | schema | Display bucket. Routing treats `h/m/l/med` aliases and any case, missing means `medium`. |
| `confidence_num` | float 0.0 to 1.0 | no | The value recall ranks by. Buckets: `>=0.8` high, `>=0.5` medium, else low. Legacy tier-only notes use the midpoints 0.9 / 0.6 / 0.3. |
| `learning_type` | string | no | Taxonomy id from the active mode: `pattern`, `correction`, `bug-fix`, `decision`, `anti-pattern`. The drain currently writes `bug-fix` for every note. Selects the glyph and the discovery-cost fallback. |
| `discovery_tokens` | int | no | Tokens the originating session spent finding this out (about transcript chars / 4). Recall shows it in the economics block. Fallback chain: this field, then `provenance.source_path` size / 4, then a per-type average (bug-fix 3000, anti-pattern 2500, correction 2000, pattern 1500, decision 1200, default 1500). |
| `title` | string | schema, `add` | Human title. Readers fall back to `name`, then a heading. |
| `category` | string | `add` | Free-form classifier. Fleet and heuristic extraction also read it. |
| `key_insight` | string | `add` | One-sentence takeaway. |
| `tags` | list of string | no | Retrieval tags. |
| `symptoms` | list of string | no | Error strings and observable signals. |
| `problem` | string | no | One-sentence problem. Recall can return it alone with `--field problem`. |
| `root_cause` | string | no | One-sentence cause. |
| `fix` | string | no | One-sentence resolution. |
| `rule` | string | no | Imperative do or do not. |
| `entities` | list of string | no | Named tech, tools, errors. |
| `causal_relations` | list of `{source, target, type}` | no | Cause to effect edges. The drain accepts the 14 relationship types below and collapses anything else to `relates_to`. |
| `links` | list | no | The template writes `[]`. No reader found in the code. |
| `source_episodes` | list of string | no | Episode ids that produced the note. The template writes it; no reader found in the code. |
| `superseded_by` | string or null | no | `uid` of the replacing note (older notes may hold an id). Recall drops a note where this is set, see [Supersession](#archive-forget-and-supersession). |
| `forget_after` | ISO timestamp or null | no | TTL. The hourly forget sweep archives the note after this instant. `null` is permanent. Unparseable values are treated as permanent. |
| `provenance` | mapping | no | `source_tool` (`claude`, `codex`, `copilot`, `gemini`), `source_path`, `content_hash`, `detected_at`, `source_memory_ids` (unique), `proof_count` (starts at 1, update increments). Recall reads `provenance.proof_count` when the top-level field is absent. |
| `language`, `framework` | string | no | Primary language or runtime. Written by the `/plugly-memory` skill when known. |
| `unverified_refs` | list of string | no | Commit-like refs in the body that do not exist in the project repo. A note where every ref is fabricated is rejected at write. |
| `source_path`, `session_id` | string | no | Written by the drain and the hooks. |

Fields that only some writers produce:

| Field | Writer | Meaning |
|---|---|---|
| `name`, `source_system`, `source_kind`, `content_hash`, `workflow_state`, `occurrences`, `supersedes` | Fleet importer | Imported fleet notes. |
| `authority` | Fleet importer, hand edit | `law` and `promoted` outrank `advisory`, which outranks `archived`. Absent is neutral. |
| `quarantine` | Fleet importer | `true` keeps the note out of claude and codex recall scope until promoted. |
| `domain` | Fleet importer | Domain bucket matched by `--domain-hint`. |
| `project`, `project_id`, `agent`, `date` | hand or importer | Optional; recall reads them for project affinity and dating. |
| `captured_at`, `source` | Hooks | Hook-captured notes (`posttooluse-minilearning`, `permission-pattern`). |

### Fields that must never appear

Rule S9: frontmatter is semantic and immutable after write. These change on every query and live only in the `learning_signals` table in `reflect.db`:

`importance`, `maturity`, `recall_count`, `helpful_count`, `ignored_count`, `stale_count`, `last_recalled_at`

Writing them into notes would dirty git on every recall and conflict across teammates. Note writers strip them.

### Who requires what

| Consumer | Required keys | Failure mode |
|---|---|---|
| `plugly-memory add` | `title`, `category`, `key_insight`, and a frontmatter block | Prints an error and writes nothing. |
| `schemas/frontmatter.schema.json` (pre-commit and CI) | `title`, `created`, `confidence` | Validation error. Extra keys are allowed. |
| Recall | none | Missing `confidence` is `MEDIUM`, missing title falls back to `name` then `(no title)`. |
| Write routing (`write_flow`) | none | Missing `confidence` routes as `medium`. |

:::caution
`scripts/validate_frontmatter.py` checks `created` as a string with format `date`. Run against a note with an unquoted `created: 2026-03-04` (YAML parses it as a date object) or a full timestamp, it fails with `is not of type 'string'`. The drain and the template write unquoted timestamps, so the schema suits hand-authored team-KB notes with `created: "2026-03-04"` rather than machine-written ones. Verified by running the script against sample files.
:::

### Confidence and team routing

`write_flow.route_document` dispatches on the `confidence` tier:

| Tier | Route |
|---|---|
| `high` | Copy note and sidecar into the team KB `documents/`, commit `feat(knowledge): <title> [HIGH]`, push to `main`. |
| `medium` or missing | Branch `knowledge/<slug>`, commit `docs(knowledge): <title> [MED]`, push, open a draft PR when `gh` is available. |
| `low`, or no team KB configured | Write a pointer to `~/.learnings/review-queue/<slug>.yaml`. |

The source note is never rewritten by routing.

## Entity sidecar

`<stem>.entities.yaml` seeds the graph. `plugly-memory add --entities FILE` copies the file next to the note. Without it, `plugly-memory add` runs a heuristic extractor (no LLM) and writes a sidecar only if it finds entities. `plugly-memory generate-sidecars` backfills missing ones.

```yaml
document_id: lrn-pool-timeout-on-cold-start-a1b2c3
extracted_at: "2026-03-04T09:12:00Z"
entities:
  - name: "sqlalchemy"
    type: technology
    description: "Python SQL toolkit"
  - name: "queuepool limit error"
    type: error
    description: "Pool exhausted before connections warmed"
relationships:
  - source: "lazy pool init"
    target: "queuepool limit error"
    type: caused_by
    description: "Connections open lazily under load"
    strength: 8
    tcommit: "2026-03-04T09:12:00Z"
    tvalid: "2026-01-10"
```

| Key | Required | Notes |
|---|---|---|
| `document_id` | strict mode | Matches the note `id`. |
| `extracted_at` | strict mode | Ingest time. Default for `tcommit`. |
| `entities[].name` | yes | Normalize to lowercase canonical form. |
| `entities[].type` | yes | `technology`, `error`, `pattern`, `function`, `concept`, `tool`. |
| `entities[].description` | yes | May be empty. |
| `relationships[].source`, `.target` | yes | Use `source` and `target`; `from` and `to` are rejected. Strict mode requires both to be listed entity names. |
| `relationships[].type` | yes | Closed enum below. |
| `relationships[].description` | yes | May be empty. |
| `relationships[].strength` | no | Integer 1 to 10, default 5. 9 to 10 direct, 5 to 7 moderate, 1 to 4 weak. |
| `tcommit`, `tvalid`, `tvalid_end` | no | ISO 8601 date or datetime. See below. |
| `superseded_by` | no | Free string naming the edge that replaced this one. |

Relationship types (14):

| Group | Types |
|---|---|
| Typed causal links (preferred) | `caused_by`, `causes`, `enables`, `prevents`, `contradicts`, `supersedes`, `part_of`, `uses` |
| Legacy, still valid | `solves`, `requires`, `relates_to`, `implements`, `configures`, `triggers` |

Prefer a causal type whenever direction is known; `relates_to` is the undirected fallback and the backfill default.

Validate with `plugin/scripts/validate_sidecar.py`:

| Flag | Effect |
|---|---|
| (none) | Checks structure, closed enums, ISO clocks, and `tvalid_end >= tvalid`. Exit 0 valid, 1 invalid. |
| `--strict` | Also requires `document_id` and `extracted_at`, strength int 1 to 10, and known edge endpoints. |
| `--backfill` | Rewrites missing or unknown relationship types to `relates_to` in place. |
| `--backfill-tcommit` | Stamps `tcommit` = `extracted_at` on edges that lack it. |

:::caution
Two enums disagree. The validator accepts the 6 entity types above, but the heuristic extractor in `entity_store.py` also emits `artifact`, `code`, `config`, `service`, `platform`, `framework`, `library`. A sidecar produced by the heuristic path can fail `validate_sidecar.py`. The drain writer emits every entity as `technology` with an empty description.
:::

### Bitemporal edge clocks

| Field | Meaning | Default |
|---|---|---|
| `tcommit` | When plugly-memory learned the edge | sidecar `extracted_at` |
| `tvalid` | When it became true in the world | `tcommit` |
| `tvalid_end` | When it stopped being true | absent means still valid |

Supersede an edge by setting `tvalid_end` and `superseded_by` on the old one rather than deleting it. `recall.py` defines `filter_edges_by_tvalid` for date-range queries (overlap test on `[tvalid, tvalid_end]`, disabled with `RECALL_BITEMPORAL_EDGES=0`), but I found no call site for it in the recall pipeline other than the A2 behavioural proof. Treat the clocks as stored and validated, not yet applied to live queries.

## Archive, forget, and supersession

Four mechanisms retire a note. They are separate and they do not share storage.

```
        ┌────────────────────┐   move pair        ┌──────────────┐
 serve  │ documents/<id>.md  │ ─────────────────▶ │ archived/    │
 archive│ + .entities.yaml   │ ◀───────────────── │              │
        └────────────────────┘      restore       └──────────────┘
        ┌────────────────────┐   forget sweep     ┌──────────────┐
 TTL    │ artifact + sidecar │ ─────────────────▶ │ .forgotten/  │
        └────────────────────┘  (+ DB archived)   └──────────────┘
```

| Mechanism | Trigger | Effect on files | Effect on DB |
|---|---|---|---|
| Soft archive | `POST /api/memories/<id>/archive` in `plugly-memory serve` | Note and sidecar move to `archived/`. Refuses if the destination exists; rolls back the note move if the sidecar move fails. | none |
| Restore | `POST /api/memories/<id>/restore` | Pair moves back to `documents/`. Refuses if a live note holds the name. | none |
| TTL forget | `forget_after` passed, hourly `reflect_forget_sweep.py` (`--dry-run`, `--now`) | Artifact and sidecar move to a `.forgotten/` sibling directory (collisions get `.1`, `.2`, ... suffixes). Best effort. | History snapshot, `status` to `archived`, `is_latest = 0`, `learning_forgotten` event. |
| Contradiction | A new learning whose title negates a similar older one (Jaccard above 0.9 and a negation marker in exactly one title) | none | Older row: history snapshot, `is_latest = 0`, `superseded_by_learning_id` set, `contradiction_detected` event. |
| Belief-revision DELETE | Drain `DELETE` action | none | `status` to `reverted`, row kept so the reason stays queryable. |

Notes for each:

- Archiving drops the note from the file-based recall corpus at once. The graph cache still returns it until `plugly-memory reindex`, which `plugly-memory serve` flags with `graph_index_stale: true`, but `recall.py` drops any candidate whose id matches a note in `archived/` or `documents/.forgotten/`, so a stale cache does not put it back in front of the model. `plugly-memory search` warns when `documents/` is newer than the graph cache.
- `archived/` (serve soft-delete) and `.forgotten/` (sweep) are deliberately separate; the sweep has its own DB accounting.
- Supersession is recorded in the database (`is_latest`, `superseded_by_learning_id`, `supersedes_learning_id`). When the DB supersedes (contradiction) or retires (belief-revision DELETE) a learning, it also writes the tombstone into the note (`status`, `superseded_by: <uid>`; `note_lifecycle.tombstone_learning`), so the note carries its own lifecycle. `recall.py` drops a candidate that has `superseded_by` set, a `status` of `superseded`, `retired` or `archived`, an id found in `archived/` or `.forgotten/`, or a matching ledger row with `is_latest = 0` (or status `superseded` or `archived`). The ledger match goes through the note at the row's `artifact_path` or a shared `content_hash`; a row with neither cannot be linked to a note file. `REFLECT_RECALL_INCLUDE_SUPERSEDED=1` disables the filter. See [Index and storage](/plugly-memory/concepts/index-and-storage/).
- Ledger statuses (`learnings.status`): `detected`, `pending`, `proposed`, `approved`, `materialized`, `indexed`, `recalled`, `superseded`, `reverted`, `rejected`, `archived`.
- Updates to `/plugly-memory` project notes keep the previous form in an append-only `<slug>.history.yaml` (`snapshot_at`, `reason`, `content_hash`, `previous` as a literal block), so a git diff shows one added entry per update. Database-side history goes to `learning_history`.

## What leaves the machine

Nothing is synced yet: nothing leaves the machine. The one consumer of the gate so far is the local **outbox** (`plugly-memory sync init`): a private git repo outside the KB that holds the gate's shared copies and commits them on every note write when `sync.enabled` is on. The outbound gate (`src/reflect_kb/outbound.py`) decides, for each file, whether it may be shared and as what text; `plugly-memory sync check` reports the result for a whole KB. The gate is default deny and read-only: it never writes the KB, never uses the network, and never changes the local note. A sync step must commit the gate's text only, never the local file.

The KB remote is meant to be your own private repository, so the gate separates what it guarantees from what it only tries:

- **Hard holds (guaranteed).** Every hard hold is judged on the original note and again on the text that would be shared, as if that text were a local note, so a transform (private-span removal, a path rewrite, tag stripping) cannot create a key such as `visibility`, a repeated key, an anchor or an excluded name that the first check never saw. Secrets (the local and the shared text are both scanned), `<private>` spans (removed first, before any rewrite; a span that is never closed, or that starts in the frontmatter and ends outside it, holds the note: `private_span_unclosed`, `frontmatter_broken_by_strip`; code is not special, see Known limits), a `visibility` other than shared or public, `sync.exclude_projects`, YAML that is not plain, files that are unreadable, oversized or linked, and the never-shared file classes. A note or sidecar that trips one is not shared.
- **Best effort (never a hold).** In frontmatter, `session_id` is hashed and `source_path` and `sources[].resource` are made relative or dropped. Home paths are written as `~`, including the munged form in a Claude project folder name. The body and the sidecar values are otherwise left as written, so they can still carry session ids and paths.

| Class | Rule |
|---|---|
| Shared | Note markdown under `documents/` (top level and non-local subfolders) and the `.entities.yaml` sidecar of a shared note. Tombstoned notes (`status`, `superseded_by`) are shared like any note. |
| Never shared | `reflect.db` and other databases, signals and history (`*.jsonl`, `*.history.yaml`), indexes and caches (`nano_graphrag_cache*`, `.venv`), locks, logs, `review-queue/`, `archived/`, `.forgotten/`, `.memory-ingest-log.yaml`, `shards/`, hidden files under `documents/`, and all of `documents/memories/` (raw originals stay on the machine). Anything else is also not shared. Folder names compare without regard to case. |
| Held back whole | Any `visibility` other than absent, `shared` or `public` (`local` is `visibility_local`; `[local]`, `private`, `local-only` are `visibility_unknown`; the key matches in any case). A `project` or `project_id` (a string, a list, or a path: any entry or path folder), any folder under `documents/` on the note's path, or any folder in its `source_path`, `provenance.source_path` or `sources[].resource`, listed in `sync.exclude_projects`. The exclusion reads every scalar in the frontmatter at any depth, under any key (dictionary keys too), and every scalar of a sidecar, as the text written in the file and before any rewrite: `2024-01-01`, `true`, `1.10` and `007` match as typed, not as the date, boolean or number they load as. It also reads the note's whole folder path under `documents/` as one string. Each text is normalised first (percent-decoded up to three times, NFKC, zero-width and other format characters removed, case folded), decoded again until it stops changing (at most ten rounds; text that still changes after that cannot be judged and holds the file: `undecodable_value`), then split into folders on `/`, `\`, `,`, `:`, `;`, `=`, `?`, `&`, `#`, line breaks (`\n`, `\r`, `\v`, `\f`, U+0085, U+2028, U+2029), and each folder is also compared without a trailing `.git` (`git@host:bob/secret.git`), on either side. The shared text is judged the same way after the rewrite, so a name that stripping a tag leaves behind (`secret <system-reminder>...</system-reminder>`) is held. An `exclude_projects` entry that is empty once normalised (`/`, `%2F`, zero-width text) would match nothing, so it is a config error (`sync check` exits 2). A folder matches when it equals an excluded name; a name written as a path (`code/secret`) needs its folders in a row. A folder with a dash and no space also matches when the excluded name's words appear in it in a row, which covers a Claude project folder name (`-home-<user>-...-<name>`, `C--Users-<user>-...-<name>`: the working path with every character that is not a letter or digit turned into `-`); the name cannot be read back exactly, so a longer name that contains those words is held too, and so is a dashed file name such as `secret-notes.md`. A value with spaces is prose: it matches only when a whole piece between separators equals the name, so `notes about secret things` is shared and `status: secret` is held; but each space-separated piece of a value that contains `/` or `\` is also read as a path, after quotes, backticks, brackets, markdown marks (`* _ | ~`), guillemets and closing punctuation around it are taken off (quotes and guillemets count in either direction; the fully unwrapped form is always tried, however many wrappers there are, then the original piece and the forms in between up to a small cap, all matched, so a name that starts with punctuation, such as `.secret` or `[legacy]`, still matches; a leading `.` or `!` is never taken off, so `.secret/api.py` is not `secret`), and pieces are also cut at `](` and `=` (markdown links, `href="..."`), so a folded value `a.py secret/b.py` and a prose mention that wraps the path in quotes, backticks or brackets are held. An excluded name with no ASCII letter or digit has no words and matches by equality only. A secret hit. No secret scanner. Frontmatter that cannot be parsed, a note without frontmatter, or one whose block has no closing `---` line (`frontmatter_unclosed`: a legacy glued fence can push keys such as `visibility` into the body). A frontmatter key repeated in any mapping, in any letter case (`duplicate_key`: YAML keeps the last copy, so `visibility: local` could be hidden behind a later `visibility: shared`). A YAML anchor, alias or merge key anywhere in the frontmatter or a sidecar (`yaml_alias`: they can hide or copy a value). Anything but plain YAML (`yaml_unsupported`): an explicit tag (`!!binary`, `!foo`), a complex or explicit key (`? key`), a key that is not a plain or quoted string without escapes (`1:`, `yes:`, `"session\x5fid"`), or nesting deeper than 32 levels. The shared frontmatter is checked again after the rewrite: it must still be plain YAML, and every `session_id`, `source_path` and `resource` at any level must hold only its rewritten form (`rewrite_unverified`, a safety net: the rewrite reaches every level); the body is not part of this check. Any unexpected error on one file holds that file (`gate_error`) and the report goes on, but `sync check` then exits 1. A broken install (an import error) or an unreadable config is not a per-file hold: the scan stops and `sync check` exits 2. A `source_path` or `session_id` that is not text or a number, or a `provenance` that is not a mapping, a `sources` that is not a list of mappings, or a `resource` that is not text (`provenance_unsupported`). Key names such as `Session_ID` match in any letter case. A file that is unreadable, over 2 MiB (`too_large`), a symlink, a hard link (`hardlink`: it could be a raw original under another name), or reached through a symlinked folder or a `..` path. A sidecar is held when it has a key the writer never emits (`sidecar_unexpected_key`: only `document_id`, `extracted_at`, `entities` and `relationships` with their own fields are shared, as scalars and lists of flat mappings). A sidecar value that names an excluded project is held (`excluded_project`). A sidecar is held with its note, and also when its note had a private span stripped (the entities may come from that span). |
| Changed in the shared copy | `<private>...</private>` spans removed; `source_path` made project-relative, or dropped when no folder on it is named like the note's `project`; `session_id` (also a bare number) replaced by a 12-character hash (also in `provenance`, `sources` and any nested mapping); a relative `sources[].resource` with a `..` folder dropped like the same `source_path`; drive-relative paths (`C:x`) and any value with a URI scheme (`file:`, `smb://`, `https://`) dropped; a `session_id` inside `sources[]` hashed; the home prefix, `/Users/<name>`, `/home/<name>` and `C:\Users\<name>` written as `~`, anywhere in a note or sidecar, and the munged form `-home-<name>` of a project folder name written as `-~` (only directly under `.claude/projects/`, so flags and URLs such as `-root` or `/-home-page.html` are left alone; a home with fewer than three path parts is skipped; a user name that contains a hyphen keeps its tail). Paths are changed by string rules only; the disk is not probed. |

A secret hit never redacts and shares: it holds the whole note, with a reason. Both the local text and the shared text are checked: the `scrub_secrets` patterns, the issue sanitizer's secret patterns (`secret:<kind>`), any `-----BEGIN ... PRIVATE KEY` line even with no END (`secret:private_key_block`), a `scheme://user:pass@host` URL (`secret:url_credentials`), a `password`, `passwd` or `pwd` assignment with any value (`secret:password_assignment`), a quoted `gitleaks:allow` marker (`secret:gitleaks_allow_marker`: gitleaks would skip that line), and `gitleaks` run on stdin when the binary is on `PATH` (`secret:gitleaks`; a failed or vanished run is `scan_error:gitleaks`). gitleaks runs in an empty temporary folder with every `GITLEAKS_*` variable removed, so a repository's `.gitleaks.toml`, `.gitleaksignore` or `GITLEAKS_CONFIG` cannot allowlist a hit. A secret inside a `<private>` span therefore also holds the note.

Without `gitleaks` only the built-in patterns run, which miss real secrets, so every note is held as `no_scanner`. Set `sync.allow_without_gitleaks = true` in a user-level `reflect.toml` to accept the built-in patterns alone (a project `./.reflect.toml` cannot set it).

Reasons `sync check` reports: `visibility_local`, `visibility_unknown`, `excluded_project`, `secret:<kind>`, `secret:gitleaks`, `scan_error:gitleaks`, `no_scanner`, `frontmatter_unparseable`, `frontmatter_unclosed`, `duplicate_key`, `yaml_alias`, `yaml_unsupported`, `rewrite_unverified`, `private_span_unclosed`, `undecodable_value`, `gate_error`, `provenance_unsupported`, `sidecar_unexpected_key`, `frontmatter_broken_by_strip`, `no_frontmatter`, `unreadable`, `too_large`, `hardlink`, `symlink`, `orphan_sidecar`, `note_held`, `private_note_sidecar`.

Setting the keys:

```yaml
# one note stays on this machine
visibility: local
```

```toml
# ~/.reflect/reflect.toml (the user config): no note of these projects is shared
[sync]
exclude_projects = ["acme"]
```

`sync check` reads the union of every layer (the plugin default, `~/.reflect/reflect.toml`, `$REFLECT_STATE_DIR/reflect.toml`, `$REFLECT_CONFIG`, `./.reflect.toml`, `REFLECT_SYNC_EXCLUDE_PROJECTS`, comma-separated): a layer can add, never remove; it warns when `./.reflect.toml` sets any `sync.*` key. The commit paths (the outbox, see `sync init`) read neither `./.reflect.toml` nor `REFLECT_SYNC_EXCLUDE_PROJECTS`: they use the policy stored with the outbox (resolved from the user-level config by `sync init`, updated by `sync policy --refresh`), the same for every writer, and refuse (exit 2) while a project-level `sync.*` key exists or the variable is set, so put exclusions in the user config. If any layer cannot be read or parsed (bad UTF-8, a folder or a dangling link where the file should be, a missing `$REFLECT_CONFIG`), or `exclude_projects` is not a list of strings, `sync check` exits 2 and the gate refuses to run.

The KB `.gitignore` that `plugly-memory init` writes for a new KB is allow-first: it ignores everything except `.gitignore`, notes and sidecars (and keeps `documents/memories/`, hidden entries, `archived/` and `review-queue/` ignored). It is a second net, not the gate.

Known limits: a note that mentions the tag in code, such as "use `<private>` tags", is held as `private_span_unclosed` (a known false hold: the filter cannot tell a quoted tag from a real one, and an opener without a closer cuts everything after it, so the gate fails closed). To share such a note, write the tag as `&lt;private&gt;` or with a space (`< private >`). Matching an excluded name is linear in the size of a value, but the constant is large for a very large one (hundreds of thousands of path pieces in one value take minutes, because each piece is tried in up to 48 unwrapped forms against every excluded name); real notes are far below that, and a KB of about 750 notes scans in under 20 seconds. The session hash is unsalted sha256 cut to 12 hex characters, so anyone who holds the local transcript names can link a hash to a session. Host names, account names and ids written in the body of a note pass through unchanged. The gate checks a path and then opens the file without following links; a folder swapped for a symlink in between is not caught (no `dir_fd` walk), so run it on a KB no other process is rewriting. The shared copy differs from the local note (paths, private spans), so it must never be written back over the local note.

## Reading the KB without plugly-memory

Everything above is YAML and markdown, so `rg`, `yq`, and `git` work. The only opaque parts are `reflect.db` (SQLite) and `nano_graphrag_cache/` (derived). `plugin/scripts/kb_export.py` (run it directly with `python`) writes a deterministic tarball of `documents/` plus a filtered copy of `reflect.db`. It skips the index; `kb_import.py` rebuilds it by reindexing.
