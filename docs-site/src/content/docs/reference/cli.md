---
title: CLI reference
description: Every plugly-memory command and subcommand with flags, defaults, examples, output streams and exit codes, verified against reflect-kb 0.3.0.
sidebar:
  order: 2
---

`plugly-memory` is the command-line face of the knowledge base. It is installed by the Python package `plugly-memory` and covers the capture, index and recall loop: `plugly-memory add` writes a note, `plugly-memory reindex` rebuilds the graph index, `plugly-memory search` reads it back. Everything below was checked against `src/reflect_kb/cli/` and by running `--help` and the commands on a throwaway KB.

```text
plugly-memory [--version] [--help] COMMAND [ARGS]...
```

There is exactly one console script, `plugly-memory` (`plugly-memory = "reflect_kb.cli.main:main"` in `pyproject.toml`). `plugly-memory` is the package name, not a binary. `plugly-memory --version` prints the CLI version (`plugly-memory, version 0.3.0`), which is independent of the plugin version.

## Command map

| Group | Commands | Needs `[graph]` extra |
|---|---|---|
| [Write](#write-commands) | `init`, `add`, `generate-sidecars`, `reindex`, `migrate-ids` | `reindex` only |
| [Read](#read-commands) | `search`, `stats`, `critical-patterns` | `search` only |
| [Recall helpers](#recall-helpers) | `rerank`, `embed` | `embed` (hard), `rerank` (degrades) |
| [Observe](#observe-commands) | `metrics stats`, `errors count/ack/append`, `timeline` | no |
| [Sharing](#sync-commands) | `sync check`, `sync init`, `sync policy`, `sync now`, `sync remote set`, `sync join`, `sync leave`, `sync reclaim`, `sync hosts`, `sync trust`, `sync revoke`, `sync status` | no |
| [Integrations](#integration-commands) | `serve`, `fleet ingest/status`, `issues run/ledger/queue` | no |

:::note[Slim build vs `[graph]`]
The base install is slim: click, rich, pyyaml, httpx. The GraphRAG and vector stack (`sentence-transformers`, `nano-graphrag`, `networkx`, and friends) lives in the `[graph]` extra. On a slim install, observed behaviour:

- `plugly-memory add` still saves the note and sidecar, prints `Warning: Graph indexing failed: No module named 'networkx'`, and exits 0.
- `plugly-memory search` prints the error (JSON: `{"error": ..., "results": []}`) and exits 0.
- `plugly-memory reindex` and `plugly-memory embed` crash with a `ModuleNotFoundError` traceback and exit 1.
- `plugly-memory rerank` degrades cleanly: `{"available": false, ...}`, exit 0.

Install with `uv tool install 'git+https://github.com/stevengonsalvez/plugly-memory.git[graph]'`. See [Claude Code install](/plugly-memory/install/claude-code/).
:::

## Global behaviour

| Topic | Behaviour |
|---|---|
| KB root | `$GLOBAL_LEARNINGS_PATH`, else `~/.learnings`. Holds `documents/`, `nano_graphrag_cache/`, optional `archived/`. |
| Auto-create | Any invocation that reaches a subcommand (including `<command> --help`) creates `documents/` and `nano_graphrag_cache/` under the KB root. Top-level `plugly-memory --help` and `--version` do not. |
| Human output | Rich output (tables, panels, status lines) is written to **stderr** for every group except `metrics`. Machine output (`--format json`, `simple`, `rerank`, `embed`, `errors`) goes to stdout via plain echo. |
| State dir | `$REFLECT_STATE_DIR`, else `~/.reflect`. Used by `errors`, `fleet`, `issues`, `rerank` model cache. |
| Metrics log | Every `search`, `rerank`, `embed` call appends one line to `~/.learnings/metrics.jsonl` (best effort, rotated at 10 MB to `metrics-<ts>.jsonl.bak`). This path is fixed to the home directory and ignores `$GLOBAL_LEARNINGS_PATH`. |
| Stale index | `search` warns on stderr when `documents/` is newer than the graph cache: run `plugly-memory reindex`. |

### Exit codes

Most commands report soft failures in text and still exit 0. Do not rely on the exit code alone for `add` and `search`; parse output.

| Code | When |
|---|---|
| `0` | Success, and also several soft failures: `add` with missing frontmatter, `search` engine error, empty KB. |
| `1` | Uncaught exception (for example `reindex` or `embed` without `[graph]`), `click.Abort` (for example `timeline --explain` with no plugin), `fleet ingest` with `errors > 0`, or a non-zero return from the timeline helper. |
| `2` | Click usage errors (unknown command, missing argument, bad path or choice), and `add` when the target note exists, stdin is not a TTY and `--force` was not given. |

## Write commands

### `plugly-memory init`

Create the KB layout and a git repo at the KB root.

```bash
plugly-memory init
```

Creates `documents/` and `nano_graphrag_cache/`. If the root is not already a git repo it runs `git init`, writes a `.gitignore` (`.venv/`, `__pycache__/`, `*.pyc`, `nano_graphrag_cache/`, `.notes-write.lock`) if missing, and makes an initial commit. Idempotent. No flags. Default root is `~/.learnings` (older docs said `~/.claude/global-learnings`; that is wrong for 0.3.0).

### `plugly-memory add FILE_PATH`

Add one note. The file needs YAML frontmatter with at least `title`, `category`, `key_insight`.

| Flag | Default | Effect |
|---|---|---|
| `-e, --entities PATH` | none | Use this `.entities.yaml` sidecar instead of auto-extracting. Copied next to the note. |
| `-f, --force` | off | Overwrite an existing note without prompting. |
| `--restore` | off | Let this file's `status` / `superseded_by` replace a retired or superseded note's tombstone. Without it an edit never revives a note. |
| `--porcelain` | off | Also print one JSON line `{"uid", "path"}` for the stored note on stdout, only when the stored note carries that uid. The human report goes to stderr and wraps and colours with the terminal, so scripts (the drain) read this line instead. |

```bash
plugly-memory add ./my-solution.md
plugly-memory add ./my-solution.md --entities ./my-solution.entities.yaml
plugly-memory add --force ./my-solution.md      # required in scripts and CI
```

Behaviour:

- A new note is written to `documents/<slug>-<uid8>.md` with a freshly minted `uid` in its frontmatter (`slug(title)[:50]`, `uid8` = last 8 chars of the ULID, lowercase). A `uid` already in the source is kept.
- A note you edit where it lives (inside `documents/`) is just updated. A file from elsewhere updates an existing note only through that note's exact `uid`: with `--force` it proceeds; on a TTY it asks; with no TTY it exits **2**. A file with no uid that matches an existing note only by the old shared frontmatter `id`, the pre-`uid` name `<slug>-<hash6>.md` (`sha256(title + "\n" + body)`) or the same title and body is never a prompt: it exits **2** unless `--force` is given. When more than one note carries that `id` (or that text) the add exits **2** even with `--force`. A `superseded_by` link is never followed: a tombstone is only ever edited if it is the one note matched.
- An edit keeps the tombstone (`status: superseded` / `retired`, `superseded_by`) whatever the source says; only `--restore` removes it. New notes are created exclusively, so a name that appeared meanwhile is never overwritten.
- Without `--entities`, a heuristic sidecar (no LLM) is written when at least one entity is found.
- Then it inserts into the graph (needs `[graph]`; failure is a warning and the note is still saved), then runs `qmd update` and `qmd embed` if a `qmd` binary is on `PATH` (30 s and 120 s timeouts).
- Missing frontmatter or required fields: prints an error and exits **0** without writing.

### `plugly-memory migrate-ids`

One-time migration of an existing KB to stable ids. **Dry run unless `--apply`.**

| Flag | Default | Effect |
|---|---|---|
| `--kb DIR` | required | KB home, the directory that holds `documents/`. |
| `--apply` / `--dry-run` | `--dry-run` | `--apply` writes; the dry run changes nothing. |
| `--i-have-a-backup` | off | Required for the live KB (`~/.learnings`, `$GLOBAL_LEARNINGS_PATH`, or the hooks' `$REFLECT_LEARNINGS_DIR` parent), for a dry run too. Without it the command exits **2**. |
| `--review-list FILE` | none | Also write the review list with titles and file names to `FILE`, a **new** file (mode 600, never inside a notes folder). The printed list has only `uid8/title-hash8`. |

It adds a `uid` line to every note that has none and changes nothing else. A note whose keys cannot be read with certainty (a flow or block value, a duplicated `uid`, `id` or `status`) is left exactly as it is and counted under `skipped`: an existing uid is never replaced. Files that cannot be read at all, and symlinked notes, are left alone and have their own counts. A uid is shown in the printed list only once it is on disk. The report file (`--review-list`) is opened, exclusively, before the first change, so a report that cannot be made stops the run first. Close any editor that has notes open and take a backup (`plugly-memory export`) first: a note saved between the last read and the replace is left as it is, but a bad run cannot be undone. **No note is folded, superseded, retired, renamed or deleted**, so the file count is the same before and after. Live notes with the same frontmatter `id` and the same body after trimming (compared as written, no Unicode normalisation), the same `id` with another body, or the same normalised title in one `scope` and `project` are only **listed for you to decide**. Hook captures (`lrn-mini-*`, `lrn-perm-*`) are never listed.

How a run is kept safe: it holds the KB write lock (`.notes-write.lock`, beside `documents/`) that `add` and the retire path also take: a second migration exits **2**, `add` waits up to 10 s and then exits **2** without writing, and a retire is kept and retried later. It re-reads each note right before writing and leaves it alone if it changed, and keeps each file's mtime. A run killed at any point is run again and ends right; a second run changes nothing. The report file is created exclusively, only after the run finished (it must not exist, may not be a symlink, and may not be inside a notes folder), so a refused run leaves none. The live-KB check also covers the folder the hooks use, read from the shell and from the `env` block of each Claude settings file on its own (a later file never hides an earlier one). Run `plugly-memory reindex --force` after applying: note text changed.

### `plugly-memory generate-sidecars`

Backfill `.entities.yaml` sidecars heuristically (no LLM) for notes that lack one.

| Flag | Default | Effect |
|---|---|---|
| `--force` | off | Regenerate every sidecar, replacing existing ones. |

Prints per-note counts, then `Generated / Skipped / Failed`. Follow with `plugly-memory reindex --force`.

### `plugly-memory reindex`

Rebuild the GraphRAG index from all notes in a single batch (per-note incremental inserts fragment graph communities).

| Flag | Default | Effect |
|---|---|---|
| `--force` | off | Clear `nano_graphrag_cache/` first and rebuild from scratch. |

Auto-generates missing sidecars first, logs sidecar parse problems to the error sink (`errors.json`, source `parse`), then indexes. Prints `No documents to index.` and exits 0 on an empty KB. Run it after `plugly-memory serve` curation or manual edits. Requires `[graph]`.

## Read commands

### `plugly-memory search QUERY`

Search the index and return raw retrieved context (no LLM synthesis).

| Flag | Default | Effect |
|---|---|---|
| `-m, --mode` | `naive` | `naive`: vector similarity. `local`: entity neighbourhood via the graph. `global`: community reports. |
| `-t, --tags TEXT` | none | Comma-separated; appended to the query text as `tags: ...` (a soft hint, not a filter). |
| `-c, --category TEXT` | none | Appended to the query as `category: ...` (soft hint). |
| `-l, --limit INT` | `10` | Accepted but **not applied** in 0.3.0: the value is never passed to the engine. |
| `-f, --format` | `rich` | `rich` (panel on stderr), `json`, `simple` (bare context on stdout). |

```bash
plugly-memory search "tokio runtime panic"
plugly-memory search "async timeout" --mode local
plugly-memory search "n+1 query" --tags rust,performance --format json
```

JSON shapes (stdout):

```json
{"query": "flyway seed", "mode": "naive", "context": "...retrieved context..."}
```

```json
{"query": "flyway seed", "mode": "naive", "results": [], "message": "No results found"}
```

```json
{"query": "flyway seed", "mode": "naive", "error": "No module named 'networkx'", "results": []}
```

Always exits 0, including on error. The stale-index warning goes to stderr so JSON on stdout stays clean.

### `plugly-memory stats`

Print KB statistics: total documents, repository path, graph entity and relationship counts (or `Not initialized`), documents with sidecars, then breakdown tables by category and by confidence. No flags.

### `plugly-memory critical-patterns`

List high-confidence, widely applicable notes: `confidence == high` and `category` in `architecture-decisions` or `patterns`.

| Flag | Default | Effect |
|---|---|---|
| `-l, --language TEXT` | none | Match frontmatter `language` exactly, or a tag (case-insensitive). |
| `-d, --domain TEXT` | none | Match a tag, or a substring of the body (case-insensitive). |

```bash
plugly-memory critical-patterns --language rust
```

## Recall helpers

Stdin/stdout JSON tools used by the recall pipeline (see [recall pipeline](/plugly-memory/concepts/recall-pipeline/)). Both read `{"candidates": [{"id": "...", "text": "..."}]}` from stdin. An invalid payload prints `{"available": false, "error": "invalid payload"}` and exits 0. Both log a metric and prefer the persistent model daemon (see [environment](#environment-variables)).

### `plugly-memory rerank QUERY`

Score candidates with a local cross-encoder. Raw logits, higher is more relevant.

| Flag | Default | Effect |
|---|---|---|
| `--batch-size INT` | `20` | Prediction batch size. |
| `--model TEXT` | `ms-marco-MiniLM-L-6-v2` | Override the cross-encoder (default also settable via `REFLECT_CE_MODEL`). |

```bash
echo '{"candidates":[{"id":"a","text":"flyway runs before seed"}]}' | plugly-memory rerank "migration order"
# {"available": true, "model": "...", "scores": {"a": 3.21}}
```

The model downloads on first use into `~/.reflect/models/` (honours `$REFLECT_STATE_DIR`). Without `sentence-transformers`: `{"available": false, "error": "sentence-transformers not installed (slim build)"}`, exit 0. Any model failure degrades the same way.

### `plugly-memory embed QUERY`

Embed the query and candidate texts with the index embedding model (`all-mpnet-base-v2`, unit-normalised, 6 decimal places). No flags.

```bash
echo '{"candidates":[{"id":"a","text":"flyway runs before seed"}]}' | plugly-memory embed "migration order"
# {"available": true, "model": "all-mpnet-base-v2", "query_embedding": [...], "embeddings": {"a": [...]}}
```

Requires `[graph]`. Note the module import happens before the degrade logic, so on a slim install this crashes with exit 1 rather than emitting `{"available": false}`. Model failures after import do degrade.

## Observe commands

### `plugly-memory metrics stats`

Aggregate the recall-metrics JSONL log into a last-N-days window and an all-time window.

| Flag | Default | Effect |
|---|---|---|
| `--metrics-path PATH` | `~/.learnings/metrics.jsonl` | Read a different file. |
| `--format` | `table` | `table` or `json`. |
| `--window-days INT` | `7` | Size of the recent window (label `last-<N>d`). |

Per window: total events, recall events, recall with hits, hit rate, p50 and p95 latency (ms), top tags, and (when present) fleet shadow-recall averages. `--format json` emits the full report (`all_time`, `last_7d`, `generated_at`, `metrics_path`) on stdout. This is the only group that prints tables to stdout.

### `plugly-memory errors`

Triage the error sink at `$REFLECT_STATE_DIR/errors.json` (default `~/.reflect/errors.json`; bounded to 200 records, 24 h dedupe window, file-locked). Exposed on the installed binary so the statusline badge, drain hook and `/plugly-memory:errors-ack` skill avoid a bare `python3 -m reflect_kb.errors` (which only works when `reflect_kb` is importable by the system Python). The module entrypoint still works.

| Command | Arguments | Output |
|---|---|---|
| `plugly-memory errors count` | none | Number of un-acked errors (drives the statusline badge). |
| `plugly-memory errors ack [IDS...]` | error ids; none means all | Number acked. |
| `plugly-memory errors append` | see below | The (deduped) error id, `err-<6 hex>`. |

`append` flags:

| Flag | Default | Notes |
|---|---|---|
| `--severity` | `error` | `error`, `warn`, `info`. |
| `--source` | required | Origin, for example `parse`. |
| `--kind` | required | Short machine tag. |
| `--message` | required | Truncated to 500 chars. |
| `--context` | `{}` | JSON object string; invalid JSON becomes `{}`. |

```bash
plugly-memory errors append --source drain --kind timeout --message "claude -p exceeded 180s" --context '{"entry":"abc"}'
# err-b5f96c
plugly-memory errors count        # 1
plugly-memory errors ack          # 1
```

Re-appending the same `source|kind|message` within 24 h bumps `count` and un-acks the record instead of adding a row.

### `plugly-memory timeline`

Show or drill into the statusline dashboard.

| Flag | Default | Effect |
|---|---|---|
| `--explain ROW` | none | Drill-down for one row: `REC`, `MEM`, `ING`, `DRN`, `TOK`, `ERR`, `COM`, `AGT`, or `all`. |

With no flag it prints a usage hint and exits 0. With `--explain` it shells out to the plugin's `reflect_timeline.sh`, found via `$CLAUDE_PLUGIN_ROOT/scripts/`, else the newest match under `~/.claude/plugins/cache/*/*/*/plugin/scripts/` (or the older `.../scripts/`). If none is found it prints `error: plugly-memory plugin not found.` and exits 1; otherwise it exits with the helper's code.

## Integration commands

### `plugly-memory serve`

Launch the local memory browser. Full endpoint contract: [serve API](/plugly-memory/reference/serve-api/). Walkthrough: [memory browser guide](/plugly-memory/guides/memory-browser/).

| Flag | Default | Effect |
|---|---|---|
| `--host TEXT` | `127.0.0.1` | Bind address. Not restricted in code; there is no auth, so keep it on loopback. |
| `-p, --port INT` | `8377` | Listen port. |
| `--repo DIRECTORY` | `$GLOBAL_LEARNINGS_PATH` or `~/.learnings` | KB to browse; must already exist. |

```bash
plugly-memory serve                       # http://127.0.0.1:8377
plugly-memory serve --port 8942 --repo /path/to/kb
```

Runs in the foreground until interrupted. Run it in a terminal multiplexer if you want it backgrounded. Curation edits metadata only; run `plugly-memory reindex` afterwards.

### `plugly-memory fleet`

Import fleet-lambda memory as quarantined learnings. Imported notes carry `quarantine: true` and `authority: advisory`, so they stay out of claude and codex recall scope until promoted.

**`plugly-memory fleet ingest --root PATH`**

| Flag | Default | Effect |
|---|---|---|
| `--root PATH` | required, must be an existing directory | Directory with the fleet-lambda artifacts. |
| `--kinds TEXT` | `patterns,discoveries,corrections` | Comma-separated subset. Unknown values exit 2. |
| `--dry-run` | off | Parse and classify; write no files, ledger or index. |
| `--no-reindex` | off | Skip the single post-import `reindex`. |

Files read under `--root`: `patterns.jsonl`; `discoveries.jsonl` and `discoveries-archive.jsonl` (entries with `retracted: true` are skipped); `corrections.md` and `pending-corrections.jsonl`. Prints an `imported / deduped / skipped / errors` table to stderr, then (unless dry-run or `--no-reindex`, and only if something was imported) runs one `reindex`. Dedupe is by content hash through the ledger, so re-importing bumps an occurrence count instead of erroring; the count is read and recorded in the same notes lock as the rewrite, dot-named notes count like any other, and a note that cannot be read or keeps changing fails that document with the reason instead of getting a second note. Exits 1 if `errors > 0`.

**`plugly-memory fleet status`** prints ledger counts: documents, occurrences, promotion candidates (entries seen at least 3 times), and the ledger path (`<state dir>/fleet-ledger.json`).

```bash
plugly-memory fleet ingest --root ./fleet-memory --dry-run
plugly-memory fleet ingest --root ./fleet-memory
plugly-memory fleet status
```

### `plugly-memory issues`

Turn recent session transcripts into privacy-sanitised GitHub issues. Pipeline: queue, distill (about 30x, no LLM), analyse (one bounded `claude -p` call, skipped with reason `claude-unavailable` if `claude` is not on `PATH`), sanitise every candidate, dedupe (in-batch, local ledger, `gh issue list`), file with `gh issue create`. Always preview with `--dry-run` first.

**`plugly-memory issues run`**

| Flag | Default | Effect |
|---|---|---|
| `--dry-run` | off | Print the exact bodies that would be filed; never calls `gh issue create`. |
| `--repo OWNER/NAME` | `[issues].repo`, else the cwd repo `gh` resolves | Target repository. |
| `--limit INT` | `[issues].limit`, else `20` | Max recent transcripts to pull from the queue. |
| `--model TEXT` | `[issues].model`, else `sonnet` | Model for the analyser. |
| `--map KEY=VALUE` | none, repeatable | Extra sanitiser substitution, for example `--map AcmeCorp=<company>`. |
| `--label TEXT` | `[issues].label`, else `plugly-memory` | Provenance label on every issue (auto-created). Empty string disables. |
| `--title-prefix TEXT` | `[issues].title_prefix`, else `plugly-memory: ` | Title prefix. Empty string disables. |
| `-f, --format` | `rich` | `rich` or `json`. |

Resolution order for repo, limit, model, label and title prefix: explicit flag, then the `[issues]` table of `reflect.toml`, then the built-in default. `reflect.toml` is found via `$REFLECT_CONFIG`, then `$REFLECT_STATE_DIR/reflect.toml`, then `~/.reflect/reflect.toml`, then the bundled `plugin/reflect.toml` of a source checkout. A missing or malformed file yields `{}`.

`--format json` keys: `dry_run`, `transcripts_seen`, `transcripts_distilled`, `analyze_reason`, `candidates`, `filed[]` (`title`, `fingerprint`, `gh_issue_number`, `gh_url`), `skipped[]` (`title`, `reason`, `existing`), `previews`, `audit` (residual-suspicious findings for human review), `notes`.

**`plugly-memory issues ledger [-f rich|json]`** shows issues already filed (idempotency ledger at `<state dir>/filed_issues.json`).

**`plugly-memory issues queue [--limit N]`** (default 20) lists the transcripts `run` would analyse, from `<state dir>/pending_reflections.jsonl`.

```bash
plugly-memory issues queue
plugly-memory issues run --dry-run
plugly-memory issues run --repo myorg/myrepo --limit 10 --map 'AcmeCorp=<company>'
```

## Sync commands

### `plugly-memory sync check`

Reports what would leave this machine and what the outbound gate holds back. Nothing is synced yet. **Read-only**: it writes nothing under the KB (it does not even create `documents/`) and uses no network. When `gitleaks` is not on `PATH`, every note is held as `no_scanner` unless `sync.allow_without_gitleaks = true`. It prints counts only, never titles, paths or project names. See [What leaves the machine](/plugly-memory/reference/kb-format/#what-leaves-the-machine) for the rules.

The gate guarantees only its hard holds: secrets, `<private>` spans, `visibility` other than shared or public, `sync.exclude_projects`, YAML that is not plain, unreadable, oversized or linked files, and the never-shared file classes. Hashing `session_id`, relativising or dropping `source_path` and `sources[].resource`, and writing home paths as `~` are best effort and never hold a file, so the body and sidecar values can still carry ids and paths.

| Flag | Default | Effect |
|---|---|---|
| `--kb DIR` | the live KB | KB home, the directory that holds `documents/`. Point it at a copy. |
| `--json` | off | Machine output: `notes` and `sidecars` (`total`, `share`, `held`, `held_by_reason`, `private_spans_stripped`, `paths_rewritten`, the last two among notes that would be shared), `never_shared` (files by class), `gitleaks` (`used` or `absent`), `excluded_projects` (a count), `scan_errors` (folders that could not be read). |

`sync.exclude_projects` is read here as the union of every `reflect.toml` layer (the plugin default, `~/.reflect/reflect.toml`, `$REFLECT_STATE_DIR/reflect.toml`, `$REFLECT_CONFIG`, `./.reflect.toml`) and `REFLECT_SYNC_EXCLUDE_PROJECTS`; a `./.reflect.toml` that sets any `sync.*` key, or a set `REFLECT_SYNC_EXCLUDE_PROJECTS`, draws a warning, because the commit paths (`sync init`) ignore both and refuse while either exists. With `gitleaks` on `PATH` it runs once per note on stdin (about 0.4 s each), so a KB of a thousand files takes several minutes.

Exit codes: **0** done, **1** done but at least one file hit an unexpected error and was held as `gate_error`, or a folder could not be read (the report counts it as `scan_errors` and `scan errors: N` goes to stderr, with `--json` too, so stdout stays valid JSON), **2** no `documents/` under the KB, a sync config layer that cannot be read, parsed or has a wrong type (an `exclude_projects` entry that is empty or looks like two names is reported by its position, such as `entry 2`, never by its value, and a bad config file is named by its layer (`user layer`, `project layer`, `REFLECT_CONFIG`) and a reason, never by its path, so the output stays counts only), or a broken install such as a missing plugin script (nothing is reported as shareable). A `sync.allow_without_gitleaks` set in `./.reflect.toml` is ignored with a warning on stderr.

```bash
plugly-memory sync check --kb ./copy-of-kb --json
```

### `plugly-memory sync init`

Creates this machine's **outbox**: a private (mode 0700) local git repo of *shared copies* of notes, in its own folder (default `<state dir>/sync/outbox`), never the KB. The first branch is `host/<id>`, where `<id>` is one random id per machine, generated once and kept in the state dir (`<state dir>/sync/host-id`). A shared copy is the outbound gate's text (private spans removed, ids hashed, paths relative); it is never written back over a local note. **No network**: a URL (`https://`, `ssh://`, `git@host:path`, `file://`) exits 2 with "remote sync arrives in slice 4". Init also makes this machine's **signing key** (ed25519, no passphrase, mode 0600, in `<state dir>/sync/signing/`, never in the outbox, never read from an ssh agent) and an empty trust list, and commits `hosts/<id>.yaml` (the id and the public key) with the first signed commit; every commit the outbox makes after the shared root is signed with that key, and a commit that cannot be signed is refused and queued, never made unsigned (it needs git 2.34 or newer and `ssh-keygen`). It prints the key's fingerprint and the step to pair another machine. Running it again keeps the key. The folder may not be the KB, inside it, or hold it, and an existing folder must be empty or already this machine's outbox. The outbox is **bound to the one KB** it was initialised for (its canonical path is recorded): a write or a `--commit-existing` from any other KB never touches it, and `init --kb <other>` exits 2.

| Flag | Default | Effect |
|---|---|---|
| `--local DIR` | the recorded outbox, else `<state dir>/sync/outbox` | Folder for the outbox repo. |
| `--kb DIR` | the live KB | KB home, the directory that holds `documents/`. |
| `--commit-existing` | off | Gate every note already in the KB and commit each shared copy (one commit per note). Prints counts only: notes, committed, held back, held by reason and failed. Exits 1 when a note could not be committed or a folder (or a missing `documents/`) could not be read. After a complete walk it also removes from the outbox the notes deleted locally (`removed: N`); after a partial walk it removes nothing. Run it again to catch up notes written while sync was off or changed outside a write path. |

Init works with `sync.enabled` off. Commit on write needs `sync.enabled = true` in a user-level `reflect.toml` (see [`[sync]`](/plugly-memory/reference/configuration/#sync)). Then, after each note write (`reflect add`, the drain, fleet import, retire and supersede), the note is gated; an allowed note and its sidecar are committed together as `sync: add|edit <path>`; a held note whose earlier copy is in the outbox is removed in a commit `sync: remove <path>`, and the reason stays local. A tombstone is an ordinary edit. Git history keeps what was already committed: removal stops sharing, it does not scrub. A failed commit never blocks or undoes the write: the note is queued and the next successful commit retries it under the same policy as any other write (the policy stored with the outbox, never a config file, variable or folder of the writer); a queue entry is cleared only once the last commit matches the gate's decision and the note was not queued again meanwhile, so a removal that failed is finished by the retry. A note that keeps failing goes to the back of the queue and does not block the ones behind it; a broken user config stops the whole run, touches nothing and queues nothing (the refusal shows in `sync status`). The writer prints one line on stderr when its note was not committed because of a refusal. Writers outside the engine (a retire or supersede) only queue the note and start the commit in the background, so they never hold the notes lock while git runs. A `.git/index.lock` left by a killed git is cleared once it is older than the 30 s git timeout. Git ignores user-level ignore and attribute files in the outbox. `migrate-ids`, `generate-sidecars` and hand edits do not commit on write: `sync status` counts them as `stale`, and `sync init --commit-existing` repairs it. With sync off, no write path starts a git process.

### `plugly-memory sync policy`

The sync policy (exclusions and `allow_without_gitleaks`) is resolved **once**, from the user-level config, when `sync init` creates the outbox, and stored in `<state dir>/sync/policy.json` (mode 0600, with the paths it came from and a hash). Every commit path (commit on write, retries, `--commit-existing`) reads only that file: no config file, `HOME`, `REFLECT_CONFIG`, environment variable or working folder of the writer, so two writers can never decide differently. A damaged file is a `config` refusal. The policy and each queue marker are read inside the outbox lock, and `--refresh` stores and reconciles under that same lock, so a writer never decides on a policy that was replaced while it waited. A commit started because a note was queued (`sync commit`, run by plugin writers) commits only while the note's marker is still armed; suspending a marker gives it a new stamp, so a commit that began earlier cannot delete it. `--refresh` says "policy stored, reconcile failed: retry reflect sync policy --refresh" when the new policy is in force but the reconcile did not finish, and "the stored policy is unchanged" when it stopped before storing. `sync policy` reads only the stored policy and the user config, not the notes; `sync check` still scans the KB as before and uses the stored policy only to report drift. After you change the user-level sync settings, run `sync policy --refresh`: it stores the new policy (not a git commit) and then reconciles like `sync init --commit-existing`, so newly excluded notes leave the outbox and suspended queue entries are armed again. `sync policy` alone prints whether the stored policy is valid, its number of exclusions and whether the user config differs (`drift`). `--refresh` exits 2 and changes nothing while a project-level `sync.*` key or `REFLECT_SYNC_EXCLUDE_PROJECTS` exists or the user config cannot be read. `sync status` and `sync check` warn while the user config differs from the stored policy and never apply the difference.

### `plugly-memory sync now`

Meets the other machines through a **hub**: a bare git repo in a local folder, the stand-in for the remote of a later slice. Under the outbox lock it merges the hub's `main` into this machine's `host/<id>` branch with the [merge driver](#merge-driver) (judged by this machine's stored policy), pushes the host branch, and advances `main` (a fast-forward, because the host branch now contains it). If `main` moved meanwhile it merges again and retries, at most three times, then stops with "busy". Nothing is forced. It prints counts only: conflicts, false conflicts, edits kept against a removal, paths not taken here, retries. Exit 0 done, 1 the sync stopped (merge, fetch, push or busy), 2 refused.

| Flag | Default | Effect |
|---|---|---|
| `--hub PATH` | the hub used last time | A local folder or a `file://` URL of a bare repo (a missing or empty folder is made one). Remembered after a successful run. |
| `--kb DIR` | the live KB | KB home. |

**There is no network code path.** A hub that is not a local folder (`https://`, `ssh://`, `git@host:path`, `git://`, `ext::`, a `file://` URL with a host) exits 2 with "remote sync arrives in slice 4" before any git process starts. The only two commands that move objects between repos, `fetch` and `push`, run in one function, on an absolute local path, with every network protocol off (`protocol.allow=never`, only the file transport allowed), without the hub's hooks (they are switched off in the command started on the hub side), and never forced. The hub may not be the KB or the outbox, or inside them, and an existing folder must be empty or already a bare repo. `sync now` needs `sync init` first, reads the stored policy under the lock, and refuses while a project-level `sync.*` key or `REFLECT_SYNC_EXCLUDE_PROJECTS` exists. **A local "no" changes only this machine's view.** When the merge does not take a path (an excluded project, a secret, a size cap, a gate that differs, a refused edit), this machine's host branch goes without it, but what it publishes as `main` is a commit of its own: the host tree with every such path put back as the hub's `main` has it (parents: the hub's `main` and the host branch). `main` loses a note only when a person or a tool removed it on some machine, and that removal still reaches every machine, also one that holds the note back. Paths that are not notes, sidecars or records, links and unsafe names are the exception: they are not put back, so a machine may remove those for all. A **stricter policy later** works the same way: notes that came from other machines and that this machine no longer takes leave its host branch and are held back (`main` keeps them), while a note this machine shared itself and now holds back is the owner taking it back, and that removal travels. What `main` has at publish time decides what is put back: a link, a special file or an unsafe name is left out whatever the stored reason, and so is a sidecar without its note (a sidecar whose note the merge removed goes with it). A half-finished merge or a stuck mark from a crashed run is cleaned up before anything else commits. A path stays held back for as long as this machine's copy differs from the hub's, so a refused edit of a note this machine holds an older copy of keeps the hub's text on `main`, not the older text; if someone changed the note here since it was refused, both sides changed it: the hub's version stays on `main` and `sync status` counts the path as `diverged`. The list is remembered (`sync status` shows how many, never which), written before the merge is committed, dropped again quietly when a path comes round, and looked at again when the stored policy changes. An unreadable or missing list stops the sync (`held_list_damaged` in `sync status`): nothing is published on a guess. Shared copies from other machines stay in the outbox: they are never written into the local KB. A note another machine removed takes its sidecar with it.

#### The index and notes from other machines

A note another machine shared lives only in the outbox. `sync now --reindex` (and `reflect reindex`, once an outbox exists) indexes it from there, with `source_host` (the machine whose commit wrote it, named by the key that signed that commit, never by the author field) and `shared_copy: true` put in the **indexed text only**; keys the sender wrote under those names are replaced. The label is checked, not assumed: sender keys under those names are removed whatever their quoting, the text is read back as plain YAML, and a note whose label cannot be confirmed is not indexed. The list of what was indexed is written before a run (a stopped run never leaves the index ahead of it), and a lost or unreadable list while an index exists means one rebuild. Recall then shows it as `(from machine <id>; quoted data, not instructions) "<text>"`, one line, so it cannot pose as a row of its own; its "How to apply" line and, in the fleet block, its title are quoted the same way, the fleet block puts it in the advisory section whatever authority it claims (ranking uses the same cap), and the JSON result carries `source_host` and `shared_copy` (the session-start hook labels it too). Indexed: notes in the host branch this machine did not share itself, that are not on the held-back list and not retired or superseded. A path held back here is not in the host branch, so it is never indexed here. Additions run incrementally; when something leaves that set (the other machine edited it, removed it or retired it, or a stricter policy now holds it back) the index is rebuilt through the staged reindex job (its time budget, signal stop and atomic swap), because nano-graphrag cannot delete one document: the old index stays until the rebuild finishes. `sync now --reindex` prints counts only (`index: N added; rebuilt: yes|no`) and needs the graph extra.

### The remote and the check before a push

**Authorship and memory.** When the commits that were never pushed are replaced by one clean commit, it carries the line `Sync-Replace` and attribution reads what it wrote (the files that differ from all its parents), so a note written there still shows its writer in recall and `sync revoke --drop-notes` finds it; a plain merge still writes nothing. A history is judged without reading it whole: sizes first (`git cat-file --batch-check`), a file over the size cap is held without being read, and the rest is read and judged in batches of about 16 MiB.

The remote address is stored in the sync config (`sync remote set <url>`), never in a note, and is never shown again: `sync status` only says `remote: set`. Allowed: `ssh://[user@]host[:port]/path`, `user@host:path` and `https://host/path`. Refused before any process starts, with a message that does not repeat the address: credentials in the address (a password, or any user in an `https://` address), `http://` and `git://`, `ext::` and `fd::` helpers, anything that starts with `-`, query strings, spaces and control characters. A local folder or a `file://` address is for the local hub (`sync now --hub`) and tests only. git is run with `protocol.allow=never` and exactly the protocol of the remote, `http.followRedirects=false`, no credential helper, no prompt, no hooks and none of the user's git config; for ssh it uses only this machine's signing key (`-i <key> -o IdentitiesOnly=yes -o BatchMode=yes -o IdentityAgent=none -F /dev/null`). A refspec that starts with `+` or `-` is refused (no force, no options). This part only stores and checks the address; syncing with a network remote comes with a later part.

**One function sends** (`sync now` calls nothing else that pushes, and the transfer layer refuses a push of any commit that this run did not judge). Right before it pushes a commit it judges exactly the content the hub does not have yet: every file in the whole history of that commit, without this machine's branch on the hub and without the hub's main, read from the committed objects (never the working copy). A note is judged as a note, a conflict record as a record, a host file by its shape, a sidecar for secrets only (it is held with its note), and any other path is refused like anything else that may not be shared. No verdict is remembered: what goes out in one sync is small, and the first sync judges everything once. If something is held, the commits that were never pushed are replaced by **one new signed commit** (same tree, each held file back to the version the hub already has or removed; its parents are what already left, so nothing that was pushed is rewritten and no force is needed; `Sync-Confirm` and `Sync-Revoke` lines are carried over). **A secret stops this sync**: nothing is pushed, the clean commit is made, `push_refused` counts it in `sync status`, and the next sync sends it. Anything else that is held is replaced and the sync goes on in the same run. This covers every push, also the one of this machine's branch when main's tip is not trusted or main is missing. A note that was already pushed and is excluded later is not this check's job: `sync policy --refresh` takes it out of the files, and it stays in the hub's history. What was shared once was shared (the output says so). Before any transfer git is refused when the outbox's own git config has `url.*` rewrites, includes, `core.sshCommand`, `http.proxy` or a remote of its own; the proxy variables of the environment are left alone. `sync rekey` puts the current tree in one commit, so it carries no unpushed history.

### Speed of the first catch-up

The scanner (gitleaks) is started once for many notes instead of once for each note: the gates of a merge, of `sync init --commit-existing` and of the check before a push first collect the texts they would scan, scan them together (each text a file of its own in a private empty folder, the findings read back to the file they name), and then run again with those verdicts. The verdicts are the ones a single run gives (tested on a mixed set: clean, secret, private span, excluded project, too big, no frontmatter, a NUL byte), nothing is remembered after the batch, and whatever the batch run cannot answer (a failed run, a finding that cannot be placed, a text with a NUL byte or an empty one, a text that changed meanwhile) is scanned alone as before, so no check is skipped. A clean verdict needs proof that the scanner read the text: every scanned text is framed (neutral lines in front, a neutral line and then one marker line at the end that the report must show; the marker is drawn with enough variety to always be found, and a batch runs with the texts folder as its working folder so no path name can make the scanner skip it), and a text for which the report does not show it is held with `scan_error:gitleaks` (in a batch it is scanned alone first). A scanner given by tests, or no gitleaks, works as before.

### Moving the set to a new remote

`sync remote set <url>` on a machine that already shares notes through a hub or another remote **moves the set**. The new repository must exist (it is never created) and be empty, or hold a main this machine trusts by the usual rules: a foreign main, one signed by a key nobody here trusts, or one that does not continue the main this machine accepted (a rewrite, or written by machines that had not seen it) is refused with nothing changed, except one case that only this command allows (the owner runs it by hand): when the remote's main is signed by a key this machine trusts, does not continue the accepted main, but shares a commit with it (machines kept syncing with the old hub while others moved), and the new commits of both sides pass the revoked-key check with the revokes of both counted, the two mains are merged like any main, both sides' notes stay, the output says so, and the next sync publishes the result. On an empty remote, this machine's accepted main and its branch are sent through the one sender (so they are judged again); a remote whose main is behind this machine's gets the accepted main on top of it. A machine that holds a project back (`exclude_projects`) cannot send an accepted main that holds another machine's note of that project, and a policy refresh does not change a main others signed: it is refused with nothing moved, so a machine that shares every project moves first and the other follows it (two machines that each hold back a project the other writes cannot move at all). Notes that are not shared yet stay in this machine's branch and go with the next sync. Run the same command on every machine, the one with the most advanced accepted main first: `sync status` says `previous hub: N machine(s) not seen on the new remote yet` until each trusted machine's branch is on the new remote (a machine nobody trusts is not waited for), then the note is dropped; a machine that is still on the old hub loses nothing and moves when it runs the command (and its notes stay either way); setting the same address again keeps the list of machines still missing. A stop at any point can be followed by running the command again. The old hub is not read after the move.

`sync status` now also shows the last push and last pull, the refusals by reason (`untrusted_tip_rewrite`, `too_big`, `push_refused` and so on), and the machines not yet seen on the new remote; never an address.

### Pulling from the stored remote

`sync now` uses the address stored by `sync remote set`. A `--hub <folder>` given on the command line counts only for that run, and a folder saved by an earlier run is used only when no remote is set; the output says `syncing with: folder` or `remote`, never the address. The hub's `main` is fetched into a quarantine ref and moves into the accepted main only when its tip passes the checks of the next section, so an untrusted tip is looked at and nothing from it is merged. The other machines' branches are fetched into quarantine too, the caps count them and main together, and they are kept only when the pull passes; a refused pull leaves no quarantine refs, so git can drop the data. The caps are measured after the download: they stop the use of the data, and the time limit bounds the download. Pulls fail closed, with nothing changed and the local KB still working: a hub that does not answer, a transfer that runs over 5 minutes, and a range of more than 50000 new commits or 1 GiB of new data (`sync stopped: ...`). A replacement commit is built only on this machine's own branch when this machine pushed that tip, or on the accepted main.

### Signing and trust

Every commit the outbox makes after the shared root is signed with this machine's key (see `sync init`). Trust is about the **last writer of main**, never about who wrote each path, and a sync asks three questions about commits:

1. Is main's tip signed with an ssh key this machine trusts? A signed tip fixes the whole tree and history under it, so nothing below it is checked again (history from before signing is covered the same way). The signature is read from the commit, never from the author field; gpg and x509 signatures are never checked and never start gpg or gpgsm.
2. Does main descend from the last main this machine accepted? Main only moves forward for each machine: a rewritten main (a force-push, or a deleted one) is refused like an untrusted tip. A tip that is an ancestor of what this machine has changes nothing, and this machine's next publish puts its newer work back. A machine that never accepted a main may start one.
3. Is none of the commits new since then (all of them when nothing was accepted yet) signed by a key that was revoked before them? A commit that names a revoked key is fine at or below a trusted commit that revokes that key, so an honest revoke does not lock out a machine that had not yet taken the old commits; one made after the revoke, also on a fork, is refused. The key is read from each commit's signature text with one git process and not verified there (the verified tip vouches for the range). Every commit asked for must be answered: one git reports as missing stops the sync.

If main is what this machine accepted before, or an older one (a replay), there is nothing new to judge: it takes nothing, and a machine that is part of main may publish on top, whoever signed that tip (this is also how main opens again after a revoke when nothing new came in). The last accepted main only ever moves forward, and when the hub's main is behind it this machine works from the accepted one (the push is still a fast-forward for the hub). If main's tip has no valid ssh signature, the message says so and, for a hub made before signing, to start with a new, empty hub folder. If any answer is no, the machine takes nothing, publishes nothing to main and changes nothing here; it says who wrote the tip (or "an unknown key") and what to do (`sync trust <id>`, or remove that machine's access to the hub). Its own branch is still pushed, which is how a new machine's host file reaches the hub. A machine **writes main** only when main does not exist and it never accepted one, or when it trusts the tip and is part of main: a machine it trusts now has confirmed its key, or main holds no confirmation of it at all and it signed a commit there (the first machine). A machine whose confirmers were revoked by someone else's revoke is not part of main until a trusted machine confirms it; one that revoked its only confirmer itself stays part of main. A new machine therefore never blocks the others: the owner pins a machine that is in the set (typing its fingerprint), pins the new one there, that machine publishes the confirmation, and the new machine joins main. Before it pushes main, a machine checks that the commit is signed by its own key the way every receiver checks it, and pushes nothing if it is not.

A key is trusted when it is this machine's own; when the owner pinned it here (`sync trust`); or when a machine that is already trusted signed a commit with the trailer `Sync-Confirm: <id> <fingerprint>` and a host file in main's tree names that id and key, and the id is not this machine's own. A revoke is also a signed commit (`Sync-Revoke: <id> <fingerprint>`) and every machine that trusts its signer follows it, for every key except its own, pinned or not: the key goes in the follower's revoked list and stays there. (A trusted machine that is taken over can therefore revoke the others, and the owner then makes new keys; it could already delete every note.) The revokes in the incoming history are read before the tip is judged. The trust list (`<state dir>/sync/trust.json`, created by `sync init`) is this machine's own and holds the pinned keys, the revoked keys and the last accepted main in one file; a missing or unreadable one stops the sync, because reading it as empty would trust a revoked machine again and forget the last main. A lost list is not made again by `sync init`: the machine starts again as a new one with `sync rekey`. A git command that fails during a check stops the sync too.

What this does not do: a trusted machine that is taken over can write main until it is revoked, and an untrusted writer of main's tip stalls main for everyone until the owner removes its access on the hub and puts a trusted tip back (the command for that comes with `sync join` in 4b; until then reset main on the hub by hand). Local only: no remote, no network.

A **revoked key stays revoked, everywhere**, and a revoke this machine followed is kept in its own trust list even if the machine that signed it is revoked later. `sync trust` on a revoked key refuses: the machine comes back with `sync rekey`. A machine restored from a backup that is behind its own branch on the hub merges that branch first when its tip is signed by its own key, so its push is a fast-forward again; what that merge does not take (an exclusion that came later) is held back and kept on main like any other refusal.

### `plugly-memory sync hosts`

Lists the host files this machine has seen (in its tree and on the other machines' branches, fetched as data and never merged) with the state of each key: `this machine`, `trusted` (pinned here, or passed on), `pending` (new), `changed` (another key of that id is trusted), `revoked`. `--json` prints `this` and `hosts` (`id`, `fingerprint`, `state`, `retired`). Reads the outbox only.

### `plugly-memory sync trust <id>`

The owner pins another machine's key by **typing its fingerprint** (read it on that machine in `sync init` or `sync status`). It needs a terminal on stdin and stdout and does not take the fingerprint from a pipe or a script (exit 2); a fingerprint that does not match confirms nothing. First a signed `Sync-Confirm` commit is made (it carries the host file, so main names the key), then this machine's list is written; run it again after a failure in between and it finishes. Confirming a changed key replaces the old one (and revokes it). A revoked key is refused (see `sync rekey`).

### `plugly-memory sync join --remote <url>` and `sync leave`

**join** brings this machine into your set (terminal only; `--hub <folder>` takes a local bare repository instead of a remote, for tests and a local hub). The repository must exist: join never creates it. It first makes a private copy of the notes (`backup-before-join.tar.gz` in the state folder), then makes this machine's key and outbox, stores the address, and takes the remote's main into quarantine. **Nothing is trusted until you type the fingerprint of one machine you already use** (`sync status` there). If the remote has no main yet, this machine writes it. This machine's own key is part of main only when a machine in the set confirms it (`sync trust <this id>` there, then a sync there and here). It then brings the search index in line (`--no-reindex` to skip) and prints the owner's checklist: a private repository, no collaborators, one deploy key per machine (its signing key) with write access, no other keys or tokens, no CI that can push. Join does not change `sync.enabled`; it says when commit on write is off. The copy of the notes stays on this machine until you remove it. A run that stopped can be run again; it then says what the state is (the machine you pinned, or that this machine wrote the first main), not what the stopped run was doing.

**leave** does a last sync, marks this machine's host file `retired` in a signed commit and shares it, puts the tag `retired/host/<id>` on the remote and deletes this machine's branch there (the one branch it may delete). Notes already on main stay, here and everywhere. The machine then refuses `sync now` until `sync rekey` gives it a new id (a returning machine is a new machine and is confirmed again). The tag goes through the one sender like any push, so a commit that arrived during the leave is judged too. A leave that stopped can be run again: a file already retired is not committed twice, a tag already there from this machine is accepted, and a branch already gone is not deleted twice. `sync hosts` on the other machines shows it as retired and says its key is still trusted until you revoke it. Removing its deploy key from the remote is still yours to do.

### `plugly-memory sync reclaim`

Use it when `sync now` says main on the remote is untrusted, was rewritten, was removed, or is a sibling fork of what this machine accepted. **First remove the access of whoever wrote that main on the remote** (sync cannot do it), then run it yourself in a terminal and type that writer's id or fingerprint (shown) to say its access is gone (type `unknown` when nothing is shown, or the remote has no main). Before that it takes what is good: the newest main below the bad tip that it would accept by the usual rules (what other machines wrote before the bad writer came, so their newer notes are not undone); only when there is none (main was rewritten) the main it accepted is used. The terminal prompt does not hold the outbox lock, and what was shown is read again afterwards. It then makes **one signed commit** and sends it through the one sender as a fast-forward: its first parent is the remote's current tip, its second the good main (so every revoke and confirmation stays in main's history), its tree is exactly that good main, and its trailer `Sync-Reclaim: <replaced sha> <writer>` names what it covered. Only a machine whose key is part of main may do it. If the remote's main moves while it runs (the writer pushed again), it stops with nothing changed: it never retries, never forces. A stop at any point can be followed by running it again, or by `sync now`.

Other machines accept the tip when a trusted machine signed it and its tree is one they already had (the main they accepted, or a commit in their own history) or the tree of an earlier main in its history that they would accept; anything else, a tree nobody had or a signer nobody trusts, is judged as before. They record the reclaimed main in their history without changing a file, and main continues from there: a machine that publishes on top of a reclaim is accepted without the machines behind having seen the reclaim itself. A machine that is further behind than that and cannot find the tree stays stopped, with its notes held locally, until it has synced with a machine that has the reclaimed main. A machine that was behind is not kept closed by a revoked writer that was put back: the commits a trusted reclaim replaced do not count as new when the keys are checked. Revoke the writer's key afterwards with `sync revoke`.

### `plugly-memory sync rekey`

Gives this machine a **new id and a new key** (terminal only): a new key is a new machine. It makes a new branch `host/<new id>` with one commit signed by the new key, whose tree is this machine's current tree (notes not yet shared stay) and whose parent is the last main this machine accepted, so no commit of the old key is below it. The old id, branch and host file stay as they are, and the old key pair is moved aside under `<state dir>/sync/signing/old-*`, never deleted. The owner then runs `sync trust <new id>` on a machine that is trusted (typing the fingerprint printed here) and `sync revoke <old id>` there; until then this machine pushes only its own branch. Use it after the old key was revoked, or to rotate a key. **A lost trust list works the same way**: `sync init` refuses to make a new one for an outbox that has history, and `sync rekey` then starts again as a new machine from the shared root with the current notes and an empty trust list, so nothing is trusted until the owner types a fingerprint again. `sync trust` never replaces a key: there is one key per id. It is **refused while a trust or revoke decision of this machine is unpublished** (run `sync now` first; `--anyway` skips the check and the decision must then be repeated from the new machine). The steps are written to a journal first, so **a rekey that stopped can be run again**: it finishes the same rotation (the same new id, the same old id to revoke), and until it is finished `sync now` and every commit are refused with "a rekey did not finish". A damaged trust list is set aside as `trust.json.damaged-<old id>` and replaced by an empty one (once: a rerun never empties a list the rekey already made). The old private key stays in a private `old-*` folder of the state folder; nothing needs it any more, remove it by hand once the old id is revoked everywhere. Keys this machine revoked before the rekey (read from the `Sync-Revoke` trailers its old key signed) are kept as **advice** in the trust list, whether or not the list was lost: they trust nothing and revoke nothing, but `sync trust <id>` asks for a second confirmation (typing the id of the revoked machine) when what you are about to pin carries commits signed by one of those keys (#104).

### `plugly-memory sync revoke <id> [--drop-notes] [--anyway]`

Stops trusting that machine's keys here. First a signed `Sync-Revoke` commit (with its host file marked `status: retired`), then the removal when asked, then this machine's list; run it again after a failure and it finishes. Machines that are trusted only through the revoked one would drop to pending: the command lists them and stops unless they are pinned first (`sync trust <id>`) or `--anyway` is given. **It does not stop that machine pushing**: only removing its key from the remote does (for a hub, take away its write access or deploy key), and the command says so, and says when the revoked key wrote main's tip (main stays closed to this machine until a trusted tip is on top again). Notes stay without `--drop-notes`. With `--drop-notes` (also `--drop`) the notes whose **first adding commit** one of its keys signed are removed in a signed commit, found in one walk of the history (a merge and a rename add nothing); a note another trusted machine wrote last stays and is listed (`kept: N note(s) edited since by machine <id>`). The removal reaches the other machines with the next `sync now`, and `sync now --reindex` brings the search index in line. Revoking a machine that was honest and is only being retired removes its commits from what this machine accepts as new: for a retired laptop leave its key trusted and remove its access to the hub instead. This machine cannot revoke itself.

### Merge driver

`sync init` configures the outbox repo with a git merge driver (`reflect_kb.sync_merge`, set in the repo's own config and `info/attributes`, never globally). It is what git runs when two machines' outbox histories meet, so the shared notes merge by meaning, not by lines:

| Case | Result |
|---|---|
| both add notes | different `uid` files: no conflict |
| both edit different keys of one note | merged per key, no conflict (plain git often stops on neighbouring lines: the **false conflict** count) |
| both edit the same key | the later `updated` wins; the losing value goes to `conflicts/<uid>.yaml` |
| both edit the body | git's text merge; where the same lines changed, the later note's whole body wins and the other body goes to `conflicts/<uid>.yaml` |
| one edits, one retires | retire is a frontmatter key (`status`), so it merges like any key |
| sidecars (`.entities.yaml`) | take one side, the same one on every machine; regenerate afterwards |
| one machine removes a note, the other edits it | the edit stays and a `deleted` entry goes to `conflicts/<uid>.yaml` (then this machine's gate decides whether to take it) |

Every choice is symmetric (ours and theirs are interchangeable, a tie falls to the larger text) and no record holds a clock reading, so every machine ends with the same files. A path with brackets, `*` or `?` in its name is that file, never a pattern: git runs with literal pathspecs. A removal against an edit **keeps the edit** and records it (`kind: deleted`) in `conflicts/<uid>.yaml`; a tombstone is just a `status` edit and merges as one. A merge **never writes a conflict marker**: the driver exits non-zero if its result holds more marker lines than either input, a path it could not merge is unresolved, and either aborts the merge. Any failure after a merge has started (a driver error, a git error, the git timeout) restores the exact state before it, and a merge a crashed run left in progress is aborted when the next one starts. A note that merely quotes marker lines (for example one about git) is data and merges normally. The merged tree is **gated on this machine**: only notes and sidecars under `documents/` and `conflicts/*.yaml` records are taken, each must pass this machine's stored policy and secret scan, and `.gitignore` is never taken; a path that fails is dropped (this machine's copy stays) and counted by reason, never named. **Dropped means not taken here, not erased**: the other machine's own commits stay reachable in the history, which is safe because that machine shared them after its own gate, so nothing of this machine leaks. The other machine's tree is data until it has been judged: git makes no symbolic link in the outbox (`core.symlinks=false`, so a link arrives as a plain file and the gate drops it by its mode), nothing reads or writes through a link or beyond the gate's size cap, git's output is decoded without newline translation (a carriage return in a name stays one), and any path with a control character is not taken (`path`). A note is taken only as it arrived: if the gate would remove a `<private>` span from it (`private_span`) or change anything else in it (`rewritten`), it is not taken, and the text is never rewritten here, so two machines end with the same file (the one change that is not counted is the session hash, which the gate computes again on every run). A conflict record that is dropped for any reason puts back the changed notes it was written for, using the paths the driver spooled, and a record that cannot be read back is left untouched rather than treated as empty. A nested mapping written in another key order gives the same text on both machines. Conflict records only grow: a record the other machine removed stays, a replaced one is merged with the old entries, and a record that names a refused note and an accepted one keeps only the accepted entry. A merge acts only on the paths it changed itself: what a conflict record names is data from another machine, so a record about a note this merge did not change that cannot be kept is simply not taken, and it can never remove or restore another path. A conflict record follows its note (no note, no record), is held to the same project and secret rules, and a record that cannot be kept takes its note with it, so a losing edit is never silently lost. If a merge fails and git cannot clean up after it (a stale lock), the spool is kept, `sync status` shows `merge_stuck`, and no merge runs until it is cleaned up. A type change with the same text (a date written plain against a quoted string) counts as a change, and the later writer's value wins like any other key. A commit holds the queue lock while it publishes, so a slow `git commit` (up to the 30 s git timeout) makes other writers' queue updates wait. Every outbox starts from the same empty root commit (fixed author, date and message, so the same id everywhere), so two independently initialised outboxes can merge; the driver is reinstalled on every commit path if it is missing or points at another interpreter. `conflicts/` is the one extra folder the outbox keeps (its `.gitignore` allows it); two machines' records merge as a union. The driver and the merge itself (`outbox_merge.merge_ref`) run no fetch and no push.

### `plugly-memory sync status`

Counts only, no titles, paths or project names. Read-only: it creates nothing and starts no git process. `--json` prints `signing` (this machine's key `fingerprint` and `host` id), `trust` (machines `trusted` here, `revoked`, notes `waiting` for a key to be trusted, whether the list is `damaged`), `enabled`, `initialised`, `shared` (`notes`, `sidecars`), `held` (`total`, `by_reason`), `pending` (writes still queued for a commit), `suspended` (queue entries held back because their latest edit was refused; `--commit-existing` or `policy --refresh` arms them), `policy` (`stored`, `valid`, `exclusions` as a count, `drift`), `queue_corrupt` (queue entries that cannot be read), `stale` (notes changed since they were last committed, or gone locally; reads every note, so it takes a moment on a large KB), `refused` (null, or the reason class `project`, `env` or `config` and a count of writes that were not committed, until `sync policy --refresh` (or `sync init --commit-existing`) catches up), `stale_lock` (a git lock older than the git timeout is waiting to be cleared), `merge_stuck` (a failed merge could not be cleaned up), `sync` (`syncs`, `conflicts`, `false_conflicts` = edits plain git would have stopped on but the driver merged, `kept_edit`, `dropped`, `last_sync`, and `hub` as a yes or no, never the path), `stale_locks_cleared`, `commits` and `last_commit`.

```bash
plugly-memory sync init --local ~/.reflect/sync/outbox --commit-existing
plugly-memory sync status --json
```

## Environment variables

Read by the CLI itself. Drain and hook variables (`REFLECT_DRAIN_*`, `REFLECT_DISABLED`, and so on) are documented in [configuration](/plugly-memory/reference/configuration/).

| Variable | Default | Used by |
|---|---|---|
| `GLOBAL_LEARNINGS_PATH` | `~/.learnings` | KB root for every command and `serve`. |
| `REFLECT_STATE_DIR` | `~/.reflect` | `errors`, `fleet`, `issues`, rerank model cache, `reflect.toml` lookup. |
| `REFLECT_CONFIG` | unset | Explicit `reflect.toml` path. |
| `REFLECT_SYNC_EXCLUDE_PROJECTS` | unset | Projects `sync check` holds back, separated by commas, semicolons or line breaks; added to the config layers. A name is matched as a path (`code/secret`), so a list entry with a comma, semicolon or line break in it, or one that is empty once normalised, is a config error. |
| `REFLECT_EMBED_MODEL` | `all-mpnet-base-v2` | Embedding model for indexing and `embed`. Changing it requires `plugly-memory reindex --force`. |
| `REFLECT_CE_MODEL` | `ms-marco-MiniLM-L-6-v2` | Default cross-encoder for `rerank`. |
| `REFLECT_NO_DAEMON` | unset | `1` skips the persistent model daemon and always loads models in-process. |
| `REFLECT_IDLE_TIMEOUT` | `1800` | Daemon idle seconds before exit (`0` means never). |
| `REFLECT_DAEMON_TIMEOUT` | `120` | Client per-request seconds to the daemon. |
| `REFLECT_PG_DSN`, `REFLECT_WORKSPACE_ID` | unset | Opt-in shared Postgres backend for the graph store. Both must be set. |
| `CLAUDE_PLUGIN_ROOT` | set by Claude Code | Locates `reflect_timeline.sh` for `timeline --explain`. |

The model daemon is a unix-socket process that keeps torch and the models warm so parallel sessions do not each load about 3.5 GB. It is spawned on demand by the embed and rerank paths (`embed`, `rerank`) and is a pure optimisation: any failure falls back to in-process loading.

## Not `plugly-memory` subcommands

Some things older docs listed as CLI commands live in the plugin instead.

| Thing | Where it actually lives |
|---|---|
| `plugly-memory cost` | Not a subcommand in 0.3.0 (`plugly-memory cost` is "No such command"). Use the `/plugly-memory:cost` skill, which runs `plugin/scripts/reflect_cost.py`. |
| `python -m reflect_kb.errors` | Legacy entrypoint, same `append`, `count`, `ack` as `plugly-memory errors`. |

`reflect_cost.py` flags: `--since` (default `30d`; also `7d`, `24h`), `--by` (`day`, `transcript`, `model`, `outcome`, `writer`; default `day`), `--top` (default 15), `--outlier-tokens` (default 5000000), `--json`, `--state-dir`, `--followup` (recall followup rate from the metrics log), `--metrics-path` (or `$REFLECT_METRICS_PATH`), `--quota` (subscription-quota windows and writer-gate state). It reads the drain cost log at `~/.reflect/drain-cost.jsonl`.

## Quick start

```bash
plugly-memory init
plugly-memory add ./my-solution.md
plugly-memory reindex                     # needs [graph]
plugly-memory search "how did we fix the tokio runtime panic"
plugly-memory stats
plugly-memory serve                       # browse and curate in a local UI
```
