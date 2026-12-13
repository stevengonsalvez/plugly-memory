# plugly-memory CLI, Per-Subcommand Reference

reflect-kb v0.1.1. All subcommands write to stderr for diagnostic output and to stdout for machine-parseable
results (`--format json`). Run `plugly-memory --version` to confirm your installed version.

**Table of contents**

- [`plugly-memory init`](#reflect-init)
- [`plugly-memory add`](#reflect-add)
- [`plugly-memory search`](#reflect-search)
- [`plugly-memory reindex`](#reflect-reindex)
- [`plugly-memory stats`](#reflect-stats)
- [`plugly-memory critical-patterns`](#reflect-critical-patterns)
- [`plugly-memory generate-sidecars`](#reflect-generate-sidecars)
- [`plugly-memory metrics stats`](#reflect-metrics-stats)
- [`plugly-memory timeline`](#reflect-timeline)

---

## `plugly-memory init`

Initialise the knowledge base on a new machine.

### Synopsis

```
plugly-memory init
```

### What it does

Creates the directory structure under `~/.claude/global-learnings/` (or `$GLOBAL_LEARNINGS_PATH` if set):

```
~/.claude/global-learnings/
├── documents/            # learning .md files land here
└── nano_graphrag_cache/  # graph index (auto-populated by add/reindex)
```

Also runs `git init` and writes a `.gitignore` that excludes the graph cache. Safe to re-run, if the
directory already exists the command is a no-op.

### Examples

```bash
# First-time setup on a new machine
plugly-memory init

# With a custom KB path
GLOBAL_LEARNINGS_PATH=~/team-kb plugly-memory init
```

### Notes

- `plugly-memory init` must be run before any other subcommand on a fresh install.
- The KB path is resolved at runtime from `$GLOBAL_LEARNINGS_PATH`. If unset, the default
  `~/.claude/global-learnings/` is used by every subcommand.
- The `.gitignore` excludes `nano_graphrag_cache/`, the graph index is rebuilt on demand
  via `plugly-memory reindex` and does not need to be committed.

---

## `plugly-memory add`

Add a learning document to the knowledge base.

### Synopsis

```
plugly-memory add [OPTIONS] FILE_PATH
```

### Flags

| Flag | Short | Default | Description |
|---|---|---|---|
| `--entities PATH` | `-e` |, | Path to a `.entities.yaml` sidecar with pre-extracted entities |
| `--force` | `-f` | false | Overwrite an existing document without prompting |

### What it does

1. Reads the source `.md` file and parses YAML frontmatter.
2. Validates that `title`, `category`, and `key_insight` fields are present.
3. Generates a stable `doc_id` = `slug(title) + sha256(title + body)[:6]` (see content-hash note below).
4. Copies the file to `documents/<doc_id>.md`.
5. Loads or auto-generates an `.entities.yaml` sidecar.
6. Inserts the document into the GraphRAG index.
7. Syncs the QMD (quantised multi-doc) index if `qmd` is on `$PATH`.

### Content-hash `doc_id` behaviour

The `doc_id` is derived from both the document title and its body:

```
doc_id = slug(title) + "-" + sha256(title + "\n" + body)[:6]
```

| Scenario | Result |
|---|---|
| Same title, same body | Same `doc_id`, idempotent re-ingest, safe to re-add |
| Same title, different body | Different `doc_id`, treated as a distinct document |
| Different title (even with similar body) | Different `doc_id`, no collision |

This replaced the previous title-only hash, which caused silent collisions when two documents shared
a slug-able title (e.g. capitalisation or punctuation differences that collapse in slugification).

### `--force` flag and the non-TTY guard

When a document with the same `doc_id` already exists in the KB:

- **TTY (interactive shell):** prompts `Document <id>.md exists. Overwrite? [y/N]`
- **Non-TTY (subprocess / ingest pipeline) without `--force`:** exits with code 2 and prints:

  ```
  Error: document <id>.md already exists and stdin is not a TTY.
  Re-run with --force to overwrite, or update the source title/body so the generated id differs.
  ```

- **With `--force`:** overwrites silently regardless of TTY state.

Use `--force` in any automated context (CI, drain script, batch ingest) to avoid silent failures.
The old behaviour (calling `click.confirm` from a non-TTY) silently aborted, dropping files from
the ingest queue without any error.

### Document frontmatter

Documents must include at minimum:

```yaml
---
title: "Descriptive title of the learning"
category: "architecture-decisions"   # or patterns, debugging, tooling, ...
key_insight: "One-sentence summary of what was learned"
---

Body of the learning document...
```

Optional fields recognised by search and `critical-patterns`:

```yaml
confidence: high        # high | medium | low
language: rust          # programming language filter
tags:
  - performance
  - async
```

### Examples

```bash
# Add a document, auto-generate entity sidecar
plugly-memory add ./learning-2024-tokio-fix.md

# Add with a pre-extracted entity sidecar
plugly-memory add ./learning.md --entities ./learning.entities.yaml

# Non-interactive overwrite (for scripts and ingest pipelines)
plugly-memory add --force ./learning.md

# Add to a custom KB path
GLOBAL_LEARNINGS_PATH=~/team-kb plugly-memory add ./shared-learning.md
```

### Notes / gotchas

- The command exits non-zero (code 1) if required frontmatter fields are missing.
- Graph indexing failure (e.g. missing `[graph]` extra) is a warning, not a hard error, the document
  is still saved. Run `plugly-memory reindex` afterwards.
- QMD sync can take up to 2 minutes on large KBs, progress is printed to stderr.
- Auto-generated sidecars use heuristic extraction (no LLM). If the document is very short or generic,
  no sidecar is written and the document contributes to vector search only.

---

## `plugly-memory search`

Search the knowledge base using hybrid GraphRAG + vector retrieval.

### Synopsis

```
plugly-memory search [OPTIONS] QUERY
```

### Flags

| Flag | Short | Default | Description |
|---|---|---|---|
| `--mode MODE` | `-m` | `naive` | Search mode: `naive`, `local`, or `global` |
| `--tags TEXT` | `-t` |, | Filter by tags (comma-separated, appended to query) |
| `--category TEXT` | `-c` |, | Filter by category (appended to query) |
| `--limit INT` | `-l` | `10` | Maximum number of results |
| `--format FORMAT` | `-f` | `rich` | Output format: `rich`, `json`, or `simple` |

### Search modes

| Mode | Technique | Best for |
|---|---|---|
| `naive` | Vector similarity only (fast) | Exact symptom matching, specific error messages |
| `local` | Entity neighbourhood graph traversal | Finding related concepts and patterns |
| `global` | Community-based search across all learnings | Broad themes, cross-cutting patterns |

### Examples

```bash
# Basic search (vector similarity, rich output)
plugly-memory search "tokio runtime panic"

# Entity-neighbourhood search for related concepts
plugly-memory search "async timeout" --mode local

# Filter by tags
plugly-memory search "n+1 query" --tags rust,performance

# Filter by category
plugly-memory search "database migration" --category architecture-decisions

# Machine-readable output for scripting
plugly-memory search "connection pool sizing" --format json

# Minimal text output (for piping)
plugly-memory search "retry strategy" --format simple

# Combine filters
plugly-memory search "cache invalidation" --tags redis --limit 5
```

### Notes / gotchas

- If the graph index does not exist, `naive` mode falls back to scanning document frontmatter.
  Run `plugly-memory reindex` first for full GraphRAG fidelity.
- `--tags` and `--category` filters are appended to the query string, not applied as strict predicates ,
  they bias retrieval rather than restrict it.
- Latency is written to the metrics JSONL log after each call. View aggregates with `plugly-memory metrics stats`.
- `--format json` writes to stdout; `--format rich` and `--format simple` write to stderr.

---

## `plugly-memory reindex`

Rebuild the GraphRAG index from all documents.

### Synopsis

```
plugly-memory reindex [OPTIONS]
```

### Flags

| Flag | Default | Description |
|---|---|---|
| `--force` | false | Rebuild every document from scratch (the live index stays in place until the rebuild completes) |
| `--batch-size N` | 50 | Documents held in memory and committed per batch |
| `--max-seconds N` | none | Stop after the current batch once N seconds have passed (exit code 75); the next run continues |

### What it does

1. Reads all `.md` files in `documents/`.
2. Auto-generates missing `.entities.yaml` sidecars (heuristic extraction, no LLM).
3. Builds a batch of `(text, entities)` tuples.
4. Calls `engine.insert_documents_batch(batch)` once per `--batch-size` documents, batch mode avoids
   nano-graphrag state issues with sequential inserts (community reports dropped, KV persistence skipped).

The build happens in a stage directory (`nano_graphrag_cache.build/`). The live
`nano_graphrag_cache/` is replaced only by a validated stage, so a killed, OOM'd or timed-out run
never leaves recall without an index:

- A **complete** run publishes. An **incremental** run that stops early (`--max-seconds`, SIGTERM)
  also publishes the documents it had committed; a `--force` rebuild that stops early keeps its stage
  and resumes, leaving the live index as it was.
- Before publishing, the stage must parse, contain every nano-graphrag store, and match its commit
  record. A `--force` rebuild is rejected (exit 1, live untouched) if any source document could not
  be read, so a transient read error cannot drop a document from the index.
- The cache's `reindex_progress.json` is its commit record. A document counts as indexed only when
  listed there: nano-graphrag writes `full_docs` first, so a document in `full_docs` alone may have
  no vectors. `plugly-memory add` records its document after indexing it.
- A cache with documents but no record (written by an older version, or by an `add` killed
  mid-write) is not extended: the next reindex rebuilds it once, while the old index keeps serving.
- Recovery after a crash mid-swap only deletes what it can vouch for: it restores the old index when
  the live directory is missing or empty, drops the leftover `.prev` only when live is a validated,
  published index, and otherwise stops with an error and touches neither directory.
- `plugly-memory add` refuses to extend an index whose record does not match its documents (for
  example after an earlier `add` was killed): it saves the document and leaves it to a reindex.
- A `--force` stage that resumes after documents were deleted or edited in the sources is rejected
  (live untouched; rerun to rebuild) rather than keeping the old documents.
- A run killed between batches resumes where it stopped. A run killed in the middle of a batch is
  discarded and restarts from the live index, as does a stage cut from a live index that has since
  changed. A batch is not started if the slowest batch so far would run past `--max-seconds`.
- Only one reindex runs at a time. `plugly-memory add` waits up to 10 seconds for a running reindex,
  then saves the document and leaves indexing to that run or the next one.

**Disk:** the stage is a full copy of the live cache, so a reindex needs roughly twice the cache
size on disk until it publishes.

**Memory:** documents and their embeddings are held one batch at a time. nano-graphrag still loads
each JSON store whole and the commit record has one key per document, so memory grows slowly with
the size of the KB; `--batch-size` does not bound that part.

### Examples

```bash
# Incremental rebuild (add missing docs to existing index)
plugly-memory reindex

# Full rebuild from scratch (clears cache first)
plugly-memory reindex --force
```

### Notes / gotchas

- Batch indexing is preferred over sequential inserts. Calling `plugly-memory add` for every document
  individually can produce an inconsistent graph; use `plugly-memory reindex` after a bulk import.
- `--force` rebuilds into the stage directory and swaps it in at the end. On a large KB this
  can take several minutes.
- This staged build applies to the file-based (nano-graphrag) cache only. The shared Postgres
  backend does not benefit from it yet.
- Run after `plugly-memory generate-sidecars` to incorporate newly generated entity data.

---

## `plugly-memory stats`

Show statistics about the knowledge base.

### Synopsis

```
plugly-memory stats
```

### What it shows

Three Rich tables printed to stderr:

1. **Knowledge Base Statistics**, total documents, repository path, graph entity count,
   graph relationship count, docs-with-entities ratio.
2. **By Category**, document count per category, sorted descending.
3. **By Confidence**, document count per confidence level.

### Examples

```bash
plugly-memory stats
```

### Notes

- If the graph index has not been built, the graph entity and relationship counts show `Not initialized`.
- `plugly-memory stats` is a read-only inspection command, it never modifies the KB.

---

## `plugly-memory critical-patterns`

Surface high-confidence, widely-applicable patterns from the KB.

### Synopsis

```
plugly-memory critical-patterns [OPTIONS]
```

### Flags

| Flag | Short | Default | Description |
|---|---|---|---|
| `--language TEXT` | `-l` |, | Filter by programming language |
| `--domain TEXT` | `-d` |, | Filter by domain keyword (matches body text and tags) |

### What it does

Filters documents where `confidence == "high"` and `category` is either `architecture-decisions`
or `patterns`. Renders each match as a Rich panel showing title and `key_insight`.

### Examples

```bash
# All critical patterns across all languages and domains
plugly-memory critical-patterns

# Rust-specific patterns
plugly-memory critical-patterns --language rust

# Backend patterns
plugly-memory critical-patterns --domain backend

# Combined filters
plugly-memory critical-patterns --language python --domain async
```

### Notes / gotchas

- Only documents with `confidence: high` in their frontmatter appear here.
- `--domain` matches against the document body and tags, it is a fuzzy filter, not a strict predicate.
- If no patterns match, a yellow "No critical patterns found" message is printed. This usually means
  the KB has no documents with `confidence: high` yet.

---

## `plugly-memory generate-sidecars`

Backfill missing `.entities.yaml` sidecars using heuristic extraction.

### Synopsis

```
plugly-memory generate-sidecars [OPTIONS]
```

### Flags

| Flag | Default | Description |
|---|---|---|
| `--force` | false | Regenerate all sidecars, replacing existing ones |

### What it does

Iterates every document in `documents/`. For each document that is missing a `.entities.yaml` sidecar
(or all documents when `--force` is set), runs heuristic entity extraction and writes the sidecar
alongside the document. No LLM is required, extraction is purely text-based.

Output shows per-document entity and relationship counts, plus a summary:

```
  My Learning Title - 4 entities, 6 relationships
  ...
Results:
  Generated: 12
  Skipped:   3
```

After running, call `plugly-memory reindex` to incorporate the new entity data into the graph.

### Examples

```bash
# Generate sidecars for documents that don't have one yet
plugly-memory generate-sidecars

# Regenerate all sidecars from scratch
plugly-memory generate-sidecars --force

# Then rebuild the graph to use the new sidecars
plugly-memory reindex
```

### Notes / gotchas

- Very short or generic documents may yield zero entities. These are skipped (counted as "Skipped").
- Existing sidecars are preserved unless `--force` is passed.
- This does not modify the graph index, run `plugly-memory reindex` afterwards.

---

## `plugly-memory metrics stats`

Aggregate the recall-metrics JSONL log.

### Synopsis

```
plugly-memory metrics stats [OPTIONS]
```

`metrics` is a subcommand group. `stats` is currently its only sub-subcommand.

### Flags

| Flag | Default | Description |
|---|---|---|
| `--metrics-path FILE` | `~/.learnings/metrics.jsonl` | Override the metrics file path |
| `--format [table\|json]` | `table` | Output format |
| `--window-days INT` | `7` | Rolling window for the "last N days" table |

### What it shows

Two tables (or a JSON object with `--format json`):

- **Last N days**, total events, recall events, recall with hits, hit rate %, p50 latency (ms),
  p95 latency (ms), top tags.
- **All time**, same metrics over the full log.

### Examples

```bash
# Default: last 7 days as Rich table
plugly-memory metrics stats

# Custom rolling window
plugly-memory metrics stats --window-days 30

# Machine-readable JSON
plugly-memory metrics stats --format json

# Custom metrics file (e.g. a team-shared log)
plugly-memory metrics stats --metrics-path /shared/metrics.jsonl
```

### Notes / gotchas

- The metrics file is written by `plugly-memory search` and `plugly-memory add` after each operation.
  If it does not exist yet, the command prints empty tables.
- The file rotates automatically at 10 MB (handled by `reflect_kb.metrics`). Historical data before
  the last rotation is not included.
- `--format json` writes to stdout; `--format table` writes to the Rich console (stderr).

---

## `plugly-memory timeline`

Show or drill into the plugly-memory statusline dashboard.

### Synopsis

```
plugly-memory timeline [OPTIONS]
```

### Flags

| Flag | Default | Description |
|---|---|---|
| `--explain TEXT` |, | Drill-down for a single row or `all`. Values: `REC`, `MEM`, `ING`, `DRN`, `TOK`, `ERR`, `COM`, `AGT`, `all` |

### What it does

**Without `--explain`:** prints a usage hint:

```
Live dashboard renders on your Claude Code statusline.
Run `plugly-memory timeline --explain <ROW>` for drill-down. ROW = REC|MEM|ING|DRN|TOK|ERR|COM|AGT|all
```

**With `--explain ROW`:** delegates to the plugly-memory plugin's `reflect_timeline.sh` helper script,
discovered in this order:

1. `$CLAUDE_PLUGIN_ROOT/scripts/reflect_timeline.sh`
2. Newest path matching
   `~/.claude/plugins/cache/*/*/*/plugin/scripts/reflect_timeline.sh`
   (or `.../scripts/reflect_timeline.sh` in older caches), for both the legacy
   `reflect` and the canonical plugin directory

The helper renders a plain-text drill-down for the requested row over the last 2 hours.

### Row codes

| Code | Statusline signal |
|---|---|
| `REC` | Recall events (session-start context injections) |
| `MEM` | Memory operations |
| `ING` | Ingest events (documents added) |
| `DRN` | Drain operations (queue flush) |
| `TOK` | Token usage per turn |
| `ERR` | Pipeline errors |
| `COM` | Compact events |
| `AGT` | Agent subcommand events |
| `all` | All rows combined |

### Examples

```bash
# Print usage hint (no plugin invocation)
plugly-memory timeline

# Drill into token usage for the last 2 hours
plugly-memory timeline --explain TOK

# Full drill-down across all signals
plugly-memory timeline --explain all

# Drill into error events
plugly-memory timeline --explain ERR
```

### Notes / gotchas

- `plugly-memory timeline --explain` requires the plugly-memory plugin to be installed:
  `claude plugin install plugly-memory@plugly-memory`. If the plugin is not found, the command
  prints an install hint and exits with a non-zero code.
- The live dashboard itself is rendered by the plugin's statusline hook, not by this command.
  `plugly-memory timeline` is the *drill-down* companion, it expands a single row.
- `$CLAUDE_PLUGIN_ROOT` can be set to point at a development checkout of the plugin, which is
  useful when iterating on the timeline script itself.
