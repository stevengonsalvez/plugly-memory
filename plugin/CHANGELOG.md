# Changelog

All notable changes to the **reflect** plugin. Format follows
[Keep a Changelog](https://keepachangelog.com/); this project uses semantic
versioning.

## [Unreleased]

## [6.3.1] - 2027-01-01

### Upgrade notes

- Upgrade the engine together with the plugin (engine 0.7.1). The search on a base install is in the engine, the time limits are in the plugin.
- Chats that are already open keep the old plugin until they are restarted. The model daemon does not need a restart: its code is unchanged.
- On a busy machine the first chat in a folder can now start without recalled notes, and later chats can be given notes up to 24 hours old.

### Fixed

- A recall on a sent prompt, or at a subagent start, that was cut at its time limit left the processes it had started running. The limit now ends all of them; what is recalled does not change.
- A new chat could wait 10 to 60 seconds for the recall at session start on a busy machine, and a recall cut by its 30 second limit left its processes running. The hook now answers within 2 seconds. The recall runs in a detached job (one per folder, two per computer) that ends everything it started, at the latest after 45 seconds. When the job is late the hook gives the folder's last result if it is less than 24 hours old and from the same branch, and otherwise nothing; a job that finds nothing removes that result.
- On a base install (no `[graph]` extra) `reflect search` fell over with `No module named 'networkx'` and recall injected nothing without saying so. Search now ranks the notes by their words (SQLite full-text search, or a plain ranked word match where that is missing), so recall works on the small install; with the extra it behaves as before. A note must share at least two words with a question of three or more, so an unrelated question finds nothing.
- When recall cannot run at all (no `reflect` command, a missing recall script, a failing search or a crashed recall), the prompt hook says so in one line, once per session, instead of nothing.

## [6.3.0] - 2026-12-30

### Upgrade notes

- Upgrade the engine together with the plugin (engine 0.7.0).
- Sharing notes between machines stays off unless `sync.enabled = true` is set in a user-level config. Nothing in this release turns it on.
- Optional: list the opening text of prompts that a machine's own timed or agent-to-agent sessions send in `[recall] skip_prompt_prefixes` in `~/.reflect/reflect.toml`, so those prompts do not run a recall.

### Added

- Recall is skipped for loop wake-up prompts, the `/loop` command itself, and prompts that start with a text listed in `[recall] skip_prompt_prefixes` (#128). Entries under 3 characters are ignored; a person's question still recalls as before.
- `sync status` says how to share each held-back note, and `sync status --held [--json]` lists them (#126).
- `sync join --remote` stops after making this machine's key and shows it, so it can be added to the remote first; a remote that does not answer gets advice by kind (host key, key not added, repository not found, https sign-in) (#125).

### Fixed

- Notes imported from an older auto-memory import with a provenance string are shared with that string in a portable form, or held back when it cannot be made portable (#127).
- One scanner run for `sync check` and for a stricter policy, in bounded groups, so memory stays flat on a large KB (#124).
- Sync trust: one machine id has one key (#118); membership is read from the accepted main when the hub is behind (#119); ids not trusted for a second key are shown (#121); the signing key is also read from `gpgsig-sha256` (#116).

### Fixed

- A `/loop` command with a task recalls on the task text again (#128 skipped every `/loop` command). Only a `/loop` that names no task (bare, an interval, or the autonomous sentinel), a wake-up line and the other notices are skipped; a task shorter than 12 characters is not searched.

- The recall answer cache is invalidated by the configured KB (`GLOBAL_LEARNINGS_PATH`), not only by `~/.learnings`, so a saved answer no longer outlives an index change when another KB folder is used.

### Added

- Sync speed (#102): the secret scanner is started once for many notes, not once each. The merge of a catch-up, `sync init --commit-existing` and the check before a push collect the texts they would scan, scan them together and then decide with those verdicts: the same verdicts as one run each (tested on a mixed set), nothing remembered between batches, and anything the batch run cannot answer is scanned alone. On made-up notes of real size the first catch-up of 300 notes went from 106 s to 3 s, and `--commit-existing` of 300 notes from 117 s to 9 s.

- Sync hardening before the first real remote (#106, #99): a note written in commits that were replaced by one clean commit keeps its writer (the replacement carries `Sync-Replace` and attribution reads what it wrote), and a history is judged without being read whole (sizes first, a file over the cap is held unread, the rest in batches of about 16 MiB). `sync rekey` writes a journal, so a rekey that stopped is finished with the same ids and nothing signs on the old branch meanwhile; it is refused while a trust or revoke decision is unpublished (`--anyway`); the old key stays in a private folder.

- Sync slice 4b, part five (#79): `sync remote set` moves the set to a new remote. The repository must exist and be empty, or hold a main this machine trusts (a foreign, untrusted or non-continuing main is refused with nothing changed); on an empty one this machine's accepted main and its branch are sent through the one sender, a remote that is behind gets the accepted main on top; unshared notes stay in the branch; `previous_hub` keeps the machines not seen on the new remote yet and `sync status` shows how many are left (never an address), plus the last push and pull and the refusals by reason; every step can be run again; a remote whose main is a sibling of the accepted one (machines kept syncing with the old hub while others moved) is joined by `remote set` only, when its tip is signed by a trusted key, shares an accepted commit, and the new commits of both sides pass the revoked-key check; setting the same address again keeps who is missing. A `Sync-Reclaim` trailer now covers only its own first parent (#111).

- Sync slice 4b, part four (#79): `sync reclaim`, for a main on the remote that is untrusted, rewritten, removed or a sibling fork of what this machine accepted. After the owner removed the writer's access and typed its id or fingerprint (terminal only), this machine first takes what is good (the newest main below the bad tip that it would accept, so notes others wrote before the bad writer are kept; the accepted main only when main was rewritten), the prompt does not hold the outbox lock, and one signed commit goes through the one sender as a fast-forward on top of the remote's tip (second parent: the good main, so revokes stay in main's history): its tree is that good main, its trailer `Sync-Reclaim: <sha> <writer>` names what it covered. Only a machine whose key is part of main may run it; if main moves meanwhile it stops once with nothing changed, never retries and never forces. Other machines accept it when a trusted machine signed it and its tree is one they had before (or an earlier main in its history they would accept), record it without changing a file, and let main continue from it. The texts of `sync now` that said the command was coming now point at it.

- Sync slice 4b, part three (#79): `sync join --remote <url>` and `sync leave`. Join (terminal only; the repository must exist) copies the notes first, makes this machine's key and outbox, takes the remote's main into quarantine, trusts nothing until the owner types the fingerprint of one machine already in the set, writes main itself when the remote has none, and brings the index in line; this machine's key is part of main once a machine in the set confirms it. A stopped join can be run again, from any point after the first step, and says what the state is. Leave does a last sync, marks the host file retired in a signed commit, tags `retired/host/<id>` on the remote through the one sender (so what it carries is judged) and deletes this machine's branch there (the only branch it may delete); a stopped leave can be run again; notes on main stay, and the machine syncs again only after `sync rekey`. A rekeyed machine keeps the keys it had revoked as advice and asks for a second confirmation before pinning a machine that carries commits signed by one of them (#104).

- Sync slice 4b, part two (#79): pull from the stored remote. `sync now` uses the remote stored by `sync remote set`; a `--hub` folder counts only for the run it is given on, and a folder saved by an earlier run is used only when no remote is set. The output says which kind was used ("syncing with: folder" or "remote"), never the address. The hub's main is fetched into a quarantine ref and only moves into the accepted main when its tip passes the 4a rules; an untrusted tip stays in quarantine and nothing from it is merged. The other machines' branches are fetched into quarantine too and the caps apply to them and main together; they are kept only when the pull passes, and a refused pull leaves nothing in quarantine. A pull of more than 50000 new commits or 1 GiB of new data, a hub that does not answer, and a transfer that runs over 5 minutes each stop the sync with nothing changed (`sync stopped: ...`), and the local KB keeps working. A tip the hub names as this machine's own branch counts as a base for a replacement commit only if this machine pushed it (#106). `sync revoke` still warns that main stays closed when the rejected tip waiting in quarantine is signed by the key being revoked, an empty new remote after a main was accepted gets a plain message (moving to a new remote comes in a later part), and the help of `sync now` and `sync remote set` says the stored remote is used. Network remotes are still not used for real: the tests use local bare hubs only.

- Sync slice 4b, part one (#79): the remote address and one function that sends. `sync remote set <url>` stores an `ssh://`, `user@host:path` or `https://` address (no credentials, helpers, options, query or fragment; never shown again); the transport allows one protocol, no redirect and no credential helper, for ssh only this machine's key, and is refused when the outbox's own git config rewrites or redirects it. Every push goes through one function that judges exactly the content the hub does not have yet in the commit it is about to push, the history of that commit included, from the committed objects and with no memory of earlier verdicts: held content in commits that were never pushed is replaced by one clean signed commit (no force), any path that may not be shared is refused, and a secret stops the push (`push_refused` in `sync status`). A note already pushed and excluded later stays in the hub's history; `sync policy --refresh` says so. Nothing syncs with a network remote yet.

- Sync slice 4a (#79): signing and trust, local hubs only. `sync init` makes a signing key per machine (ed25519, private, in the state dir) and `hosts/<id>.yaml`; every outbox commit is signed and an unsigned one is refused. A sync merges main only when its tip is signed by a key this machine trusts, it descends from the last main this machine accepted, and none of the commits new since then is signed by a revoked key; otherwise it takes and publishes nothing and says who wrote the tip. A machine writes main only when its own key is part of main, so a new machine joins by the owner pinning one machine and confirming the new one (the fingerprint is typed in a terminal). `sync hosts`, `sync trust <id>` and `sync revoke <id> [--drop-notes]` (a signed revoke every machine that trusts the signer follows, for every key but its own; it says that only removing the key from the remote stops a machine pushing). A revoked key stays revoked everywhere, and a followed revoke is kept in the trust list; `sync rekey` gives a machine a new id and key on a new branch to come back with. The last accepted main only moves forward, a machine that is part of main may publish when nothing new came in, and a machine restored from a backup catches up with its own branch on the hub. Recall names the source machine from the signing key, not the author field. No network path.

- Sync slice 3b part 2a (#79): `reflect sync now --hub <folder>` merges a local hub's `main` into this machine's host branch with the merge driver, publishes the host branch and advances `main` (retried a few times if it moves), and `sync status` counts syncs, conflicts and false conflicts. Local folders only: any other hub exits 2 ("remote sync arrives in slice 4") before git runs; fetch and push exist in one function, on a local path, with network protocols and the hub's hooks off. A note this machine does not take (an exclusion, a secret, a refused edit) is put back on `main` as the hub has it, so one machine's setting never removes a note for the others. A note another machine removed takes its sidecar with it, and only a 12-character session hash is masked when judging a shared copy. Notes that came from other machines are indexed from the outbox (`sync now --reindex`, `reflect reindex`) with their source machine, leave the index when they are edited, removed, retired or held back here, and recall shows them as quoted data from that machine.

- Sync slice 3a (#79): an outbox of shared copies and commit on write. `reflect sync init --local <dir>` makes a private (0700) local git repo, outside the KB, with one stable host id per machine; `reflect sync status` shows counts only. With `sync.enabled = true` (off by default, user-level config only) every note write (`reflect add`, drain, fleet import, retire and supersede) gates the note and commits its shared copy to `host/<id>`; a held note's earlier copy is removed in a commit; a failed commit is queued and retried and never blocks the write. No network code path: a URL is refused. The outbox is bound to its KB, a failed removal is finished by the retry, the sync policy is stored with the outbox when it is created and read by every commit path (`sync policy --refresh` updates it and reconciles; a project-level `sync.*` key or a set `REFLECT_SYNC_EXCLUDE_PROJECTS` makes the commit paths refuse, and `sync status` shows the refusal), a refused edit suspends its queue entry, a queue entry is cleared only if nobody queued the note again, status and commit-existing never open a pipe, a link or an oversized file, one bad queue entry does not starve the rest, `--commit-existing` removes notes deleted locally, retire and supersede never run git under the notes lock, and `sync status` reports stale notes (`migrate-ids`, hand edits). Merge driver, `sync now` and reindex are slice 3b.

### Added

- Sync slice 3b part 1 (#79, fixes #93): the three writer races of #93 are closed (a refusal that needs no lock is decided before it; eligibility and the stamp are read together and checked again before anything is published; a refresh resolves the user config under the lock it stores under), and the outbox gets a frontmatter-aware git merge driver (per-key frontmatter merge, later `updated` wins and the loser goes to `conflicts/<uid>.yaml`, git text merge for bodies, the same result on every machine, never writes a conflict marker; a merge that fails partway is aborted; delete against edit keeps the edit; the merged tree is gated on the receiving machine; every outbox shares one root commit). `sync now`, reindex and recall labels follow in part 2.

## [6.2.0] - 2026-12-25

### Upgrade notes

- Upgrade the engine together with the plugin. The drain needs
  `reflect add --porcelain` from engine 0.6.0; on an older engine it stops
  with the queue intact.
- Run `reflect daemon stop` once after upgrading, so the model daemon restarts
  on the new build.
- `reflect migrate-ids --kb <dir>` is optional. It is a dry run by default and
  refuses the live KB without `--i-have-a-backup`.

### Fixed

- Outbound gate follow-ups (Closes #88): text that still changes after the
  percent-decode cap is held (`undecodable_value`) instead of allowed; the per-piece form cap is exact; `sync check --json` also prints
  `scan errors: N` on stderr; `REFLECT_SYNC_EXCLUDE_PROJECTS` is split by one rule
  (commas, semicolons, line breaks) in the plugin cascade and the outbound gate.
- `sync.exclude_projects` now also holds a note whose excluded project path sits
  inside quotes, backticks, brackets or markdown marks in prose, also after a
  closing quote and a comma, in a markdown link or an `href`; a name that starts
  with punctuation (`.secret`) still matches. Config errors for an
  `exclude_projects` entry name it by position, never by value, and a bad config
  file is named by its layer, never by its path, so `sync check` output stays
  counts only. Refs #88.
- `kb_import` now runs `reflect reindex`; it called a command that does not
  exist.

### Added

- Stable note ids and note lifecycle, in the notes (refs #80, fixes #19):
  - `uid` (ULID) in frontmatter on every write path: `reflect add`, drain, the
    mini and permission hooks, fleet import. `id` and `name` are kept. New notes
    are named `<slug>-<uid8>.md` (uid8 = last 8 characters of the ULID,
    lowercase); old names never change.
  - Edits rewrite the same file. An edit never revives a retired note
    (`reflect add --restore` is the explicit way).
  - Retire and supersede are written into the note as tombstones
    (`status: retired|superseded`, `superseded_by: <uid>`). No file is deleted.
    Recall skips `retired` as well as `superseded`.
  - `reflect.db` lifecycle is rebuilt from the notes (`note_lifecycle.py
    rebuild`), forward only, so a retirement that exists only in the DB is never
    undone. It runs after `kb_import` restores a DB, and on demand.
  - `reflect migrate-ids --kb <dir> [--apply]`: one-time migration, dry run by
    default. It adds a `uid` line to notes that lack one and changes nothing else:
    it never folds, supersedes, retires, renames or deletes a note. Refuses the
    live KB without `--i-have-a-backup`, dry run included.
  - `reflect add --porcelain` also prints one JSON line (`uid`, `path`) on
    stdout for the stored note, for scripts.
  - Notes' text changes (uid line, tombstones), so the graph index keeps the old
    text until `reflect reindex --force`.
- `reflect sync check` and the outbound gate (`reflect_kb.outbound`): a read-only
  report of what would leave the machine and what is held back, with counts only.
  Nothing is synced yet. Hard holds: secrets, `<private>` spans, `visibility`
  other than shared or public, `sync.exclude_projects`, YAML that is not plain,
  unreadable, oversized or linked files, and the never-shared file classes. Best
  effort, never a hold: session ids hashed, source paths made relative or dropped,
  home paths written as `~`. New config: `sync.exclude_projects`,
  `sync.allow_without_gitleaks`, env `REFLECT_SYNC_EXCLUDE_PROJECTS`. Exit codes:
  1 when a file hit `gate_error` or a folder could not be read, 2 for a config
  error or a broken install. `reflect init` now writes an allow-first `.gitignore`.

### Changed

- `reflect_config.load_config` (the hooks' loader) now also reads
  `$REFLECT_STATE_DIR/reflect.toml` and `$REFLECT_CONFIG` as user-level layers,
  between `~/.reflect/reflect.toml` and `./.reflect.toml`. The engine loader
  already did; both now take the paths from `user_layer_paths()`.

## [6.1.0] - 2026-12-23

### Model daemon CPU

The daemon caches embeddings per text (bounded LRU + TTL), caps torch and
OMP/MKL threads (default 2), runs at nice 10, and counts calls per caller
(`reflect daemon stats`). The prompt hook skips wake and orchestration
notices. Knobs: `REFLECT_EMBED_CACHE_SIZE`, `REFLECT_EMBED_CACHE_TTL`,
`REFLECT_DAEMON_THREADS`, `REFLECT_DAEMON_NICE`.

**Upgrade:** a running daemon keeps the code it started with, and recall
traffic keeps it from idle-exiting. After upgrading run `reflect daemon stop`
once; the next call starts the new build.

## [6.0.1] - 2026-12-13

### Learning notes are Open Knowledge Format (OKF) v0.2 concepts

Every writer (drain extract, mini and permission hooks, `reflect add`, fleet
import, team share, `/reflect` project notes) now emits OKF v0.2 frontmatter
(exceptions below):
lowercase `type` (legacy `LEARNING` is normalized on write), `title`,
`description` (from `key_insight`), `generated {by, at}` with the writer actor
(e.g. `reflect-drain/<version>`), `sources[]` from `source_path`/`session_id`,
and `stale_after` mirrored from `forget_after` (kept for back-compat). All
reflect keys stay as OKF extension keys. Shared code: `reflect_kb.okf` plus the
stdlib-only `okf_profile.py`, vendored byte-identically into `plugin/scripts/`
(Python 3.9 compatible, since the drain runs under the system `python3`).

**Exceptions.** The mini and permission hooks, when installed in a layout
without `plugin/scripts/` (so `okf_profile.py` cannot be imported), fall back
to a minimal renderer: `type: learning` plus the captured fields, but no
`generated` or the other keys `okf_profile.to_okf` derives. `reflect add` and
team share preserve a note's original bytes, without adding OKF keys, when its
frontmatter cannot be parsed or safely edited (invalid YAML, non-UTF-8 bytes);
`reflect add` prints a warning, team share copies it silently.

**Rule S9 reworded.** Frontmatter stays immutable after write, with one narrow
carve-out: only `status`, `verified` and `stale_after` may be rewritten in
place, through `reflect_kb.okf.set_lifecycle_fields`. `reflect serve` archive
now sets `status: deprecated` and restore puts back the prior value;
observation notes keep their own `status: active|retired` untouched.

**Parser change, check your KB.** Note readers (`reflect add`, `reflect serve`,
fleet import, team share) now split frontmatter on `---` delimiter LINES
instead of any `---` text. A note with `---` inside a frontmatter value (e.g.
`title: cost --- benefit`) was previously misread or rejected; it now parses
correctly, so its generated doc id can differ on re-add and leave a duplicate
next to the old copy. After upgrading, run `reflect reindex` and dedupe any
such pairs. Notes whose closing fence is glued to the last value (written by
`/reflect` without PyYAML before this release) are still read, but are not
rewritten in place.

### Changed

- Learning notes are written as Open Knowledge Format (OKF) v0.2 concepts (details above).
- Install and update hints in the cost, export, ingest and status skills and the learnings CLI now point at the `plugly-memory` marketplace and repository.
- The migration guide adds per-platform install notes (Python version and torch backend requirements) and the correct launchd paths.
- The release workflow compares SemVer numbers by digit count, so very large identifiers no longer compare equal.

### Added

- **macOS launchd migration.** `plugin/launchd/migrate-launchd.sh` replaces the legacy `com.reflect.*` jobs with `com.plugly-memory.*` transactionally, keeps disabled jobs disabled, and undoes the move with `--rollback`.
- **APM distribution channel.** `scripts/build_apm_package.py` generates a
  Microsoft APM (apm-cli 0.33.0) package from `plugin/` into `build/apm/reflect`:
  the 10 skills, one hook file per agent (Claude 13 events, Codex 10, Copilot 13,
  camelCase Cursor 10) and the runtime bundled under `.apm/hooks/rt/`. It is an
  extra channel for Codex, Copilot and Cursor and wires agents only: it does not
  install the `reflect-kb` CLI, launchd timers, the post-commit hook or the KB
  bootstrap. A new `apm` CI job installs it into a fake HOME with the pinned
  apm-cli. Live hook firing in Codex, Copilot and Cursor is unverified.

### Fixed

- **Model daemon on Apple Silicon.** The daemon no longer crashes on its first request on macOS (models now load on cpu, `REFLECT_EMBED_DEVICE` overrides), so recall stops falling back to a ~70 s in-process load; its stderr now goes to a private bounded log instead of `/dev/null`.
- **Recall per-prompt cap.** `filter_to_new` counted the `## Prior learnings`
  header against the 3-learning cap, so only 2 learnings reached the model per
  prompt. The header no longer counts, and an all-already-injected result now
  injects nothing instead of a lone header.
- **Recall ignored supersession.** Recall now drops notes retired by frontmatter
  (`superseded_by`, `status` superseded or archived), by `archived/` or
  `documents/.forgotten/`, or by a ledger row with `is_latest = 0`, before
  ranking. `REFLECT_RECALL_INCLUDE_SUPERSEDED=1` restores the old behaviour.
- **Drain dry run lost work.** `REFLECT_DRAIN_DRY_RUN=1` consumed the queue
  entry, wrote a cost row against the daily cap and recorded cascade chunk
  hashes. A dry run now leaves all durable state untouched.
- **Claude adapter wrote a dead hook.** `claude_adapter.py install` now refuses
  and points at `claude plugin install`; `uninstall` still removes entries it
  wrote earlier.
- **LoCoMo `arms_off`.** The harness left the arm env vars unset, which means
  ON, so `arms_on` and `arms_off` ran identical retrieval. `arms_off` now
  exports `=0` for every arm. Stored results from the old pair are not a valid
  ablation and must be re-run.
- **Model daemon is a singleton.** One daemon runs per user, model pair and `TMPDIR`; a busy daemon no longer spawns an orphan, and orphaned or idle daemons exit on their own.
- **Reindex no longer wipes or exhausts memory.** It runs in resumable batches, never replaces the live index with a failed or partial build, and no longer copies the embedding model on every insert (about 4.5 GiB for a 60-document reindex).
- **Reindex timeout is enforced.** The drain stops reindex cleanly at its time limit (exit 75) and treats a timeout as incomplete rather than failed, with or without a `timeout` binary.
- **`reflect add` no longer loses a note during a reindex.** It waits for the reindex lock before writing the live cache.
- **Windows job cleanup and launcher detection.** The adapter starts suspended inside its job so no grandchild escapes, the job handle always closes, and only a recognised absolute `env` shebang resolves Python.
- **Workspace root is resolved once.** Settings and project-scope filtering no longer disagree about the project directory.
- **Copilot install refusal explains the fix.** It says how to keep custom hooks by renaming the file to another `.json` drop-in.

## [6.0.0] - 2026-11-11

### Changed

- Canonical plugin, marketplace and base skill name is `plugly-memory`.
  Namespaced commands use `plugly-memory:recall` and sibling names.
  `/reflect` remains a compatibility skill without its own lifecycle hooks.
- Adapters deploy shared runtime under `skills/plugly-memory` and
  recognize legacy `reflect-kb/adapters/*` ownership during upgrades.
  Codex replaces exact legacy hook commands; Copilot replaces recognized
  `reflect.json` registrations with `plugly-memory.json`.
- Hooks honor `PLUGLY_MEMORY_*` before legacy `REFLECT_*` settings.
  Existing state directories, database, queue and lock filenames stay shared.
- Agentic capture invokes the canonical skill; recursion detection accepts
  both skill identities. CLI lookup prefers `plugly-memory`, then `reflect`.

## [5.2.5] - 2026-08-11 - Single-shot extract is the default writer

Patch, but it changes which writer the drain runs. `REFLECT_DRAIN_WRITER` now
defaults to `extract` (shipped opt-in in 5.2.3); set it to `agentic` to opt back
into the legacy loop.

**Why now.** 5.2.4 bounded the writer's input, and the oversized transcripts
from #34 did then reach the model — but on the agentic path they still failed.
The loop re-sends its whole growing conversation every turn, so the context
wall is reached mid-run no matter how small the input started. Bounding cannot
fix that; the growth is the loop.

**Measured on the two 1.5MB transcripts from #34**, real `claude`, isolated
state dir:

| writer  | turns | tokens    | cost  | outcome                          |
|---------|-------|-----------|-------|----------------------------------|
| agentic | 17    | 1,503,423 | $1.07 | partial_max_turns, nothing kept  |
| extract | 1     | 77,982    | $0.40 | ok — 3 learnings written         |

Extract's context is fixed at (session baseline + slice), so it cannot grow
into the wall at all, and a single turn cannot partial_max_turns. The agentic
loop stays reachable and is still the automatic fallback whenever no slice
exists (a missing slice means there is nothing for the single-shot prompt to
read) and for skill_refresh entries.

Regression cover: `plugin/tests/test_drain_writer_default.py` drives the real
drain script and asserts the default takes the extract path while
`REFLECT_DRAIN_WRITER=agentic` still selects the legacy loop.

## [5.2.4] - 2026-08-11 - Oversized transcripts no longer kill the learning loop

Patch. Fixes a total, silent outage of the drain: no learning was written
between 2026-07-31 and 2026-08-10 while the logs and statusline reported a
healthy system (issue #34).

**The problem.** Sessions crossed ~1.5MB of transcript. Measured: 367K tokens
raw, 162K tokens of dialogue alone, against a 200K context of which ~64K is
already spent on the drain child's own baseline. Whenever no cascade slice
bounded the input -- `REFLECT_DRAIN_CASCADE=0`, a missing signal detector, a
cascade crash -- the drain handed the writer the whole file and `claude -p`
returned `Prompt is too long` before doing any work.

That alone would have been survivable. The second defect made it total: the
size rejection was classified `poisoned` and charged one unit of
`REFLECT_DRAIN_DAILY_MAX`, even though it spent zero tokens and no retry could
help. Twenty oversized transcripts consumed the entire day's budget, so every
transcript that *would* have fit was starved behind them. The only symptom was
`daily cap reached (today=20 >= 20); exiting`, which is exactly what ordinary
throttling looks like.

**The fixes.**

- Size failures are quarantined with `entries=0` under a new
  `quarantine_oversized` outcome, so they never consume the daily budget and
  the queue advances to the next entry. Non-size poisons (credit exhausted,
  generic wedge) keep the old budget-consuming path.
- The cap log now reports `successes=N failures=M`, and a cap reached entirely
  by failures logs a WARNING and raises `drain_budget_all_failures`. The writer
  result text is logged on the quarantine and respawn paths -- the old log
  recorded that an entry was poisoned but never why.
- `reflect_cascade.py bound` writes a head+tail view of a transcript capped at
  the slicer's own `_MAX_SLICE_CHARS`, privacy-filtered like a slice. The drain
  caps any target the cascade did not slice at `REFLECT_DRAIN_MAX_INPUT_CHARS`
  (default 60000) before handing it over. The tail is read directly off the
  file because `reflect_gate.extract_dialogue` stops at its char budget from
  the FRONT, so a head-only bound would drop the end of the session -- which is
  where the corrections are.

New env: `REFLECT_DRAIN_MAX_INPUT_CHARS` (default 60000).

Regression cover: `plugin/tests/test_drain_size_failure_budget.py` and
`plugin/tests/test_drain_bounded_writer_input.py` drive the real drain script
against a stub `claude` that measures the file it is pointed at and rejects
anything over its context, so a >200K-token transcript must still let the queue
advance to the next healthy entry.

## [5.2.3] - 2026-07-18 - Single-shot extraction writer (linear cost)

Minor, shipped as a patch. Adds an alternative drain "writer" behind a flag.
**Opt-in: `REFLECT_DRAIN_WRITER` defaults to `agentic` (the existing loop); set
it to `extract` to use the new single-shot path.** It ships opt-in rather than
default while the corpus-write integration bakes (two review rounds found and
fixed data-loss defects in it).

**The problem.** The writer was the `claude -p "/reflect"` subprocess the drain
spawned, run as an agentic loop: read slice, search corpus, read template,
write .md, write sidecar, run `reflect add`, summarize, each an assistant turn.
The API has no memory, so every turn re-sent the whole growing conversation.
Cost therefore grew ~quadratically with turns (measured: 20 turns = 6.8M tokens
= $4.42; one uncapped run = 242M tokens = $110). On real backlog transcripts the
writer exhausted the 16-turn cap mid-workflow and wrote **nothing**, at ~$1.2 a
failure.

**The fix.** `extract` mode does ONE tool-free `claude -p` call
(`--allowedTools "" --max-turns 1`): the model reads the slice (which already
carries the belief-revision block) and emits a JSON action list, and
`drain_extract.py` executes it deterministically: CREATE via `reflect add`
(the same canonical corpus write), UPDATE/DELETE via `reflect_cascade.py
revise`. No file I/O or CLI calls burn model turns. Cost is linear in slice
size, and a single turn cannot partial_max_turns.

**Measured, real transcripts** (the class that failed agentic): 216KB and 654KB
sessions each captured 2 learnings in 1 turn at ~84K tokens / ~$0.37, versus the
agentic path's ~$1.2 and zero capture. Draining the backlog drops from a ~$200
estimate to roughly $15-20.

The writer path is selected by `REFLECT_DRAIN_WRITER`; extract only runs when a
slice exists and the trigger is not skill_refresh, else it falls back to
agentic. All downstream cost/outcome/chunk-hash bookkeeping is unchanged.

Hardening (found in review before merge): a run that captured nothing but
reported per-note write failures is now scored a failure, so the transcript
stays queued instead of being dropped; the entity sidecar carries the
`description` field validate_sidecar requires, so entities and relationships are
no longer rejected; UPDATE/DELETE target ids are restricted to the ids the
slice's revision block actually listed, so an untrusted transcript cannot retire
an arbitrary learning; the model-controlled causal-link type is whitelisted to
the closed enum (a raw value was a frontmatter-injection vector); the note and
its sidecar share one id; extract-written notes also record a learnings row
keyed on the transcript so `record-chunk` provenance links them; and the model
call is given a timeout below the entry budget so the reflect-add pass is not
SIGTERMed mid-index.

## [5.2.2] - 2026-07-16 - Drain now actually captures: skill paths + turn budget

Patch. Follows 5.2.1, which restored skill registration but left the drain
running without capturing. Two defects, both proven on real drain runs.

**Skill asset paths never resolved.** Five SKILL.md files cited their assets,
scripts, and references with bare relative paths (`assets/learning_template.md`)
that resolve against the skill's own directory. Those directories live at the
plugin root, so the paths pointed nowhere. A model reading them does not error,
it goes hunting: every drain run burned about three turns guessing
`plugin/skills/reflect/assets/`, falling back to `find`, then reading the real
path. Two skills (export, cost) were worse, invoking scripts at
`${CLAUDE_PLUGIN_ROOT}/scripts/...`, which is missing the `plugin/` segment and
never ran. Rewrote 18 references to `${CLAUDE_PLUGIN_ROOT}/plugin/...`; the one
genuinely skill-local path (recall's own `scripts/recall_stages.py`) was left
as is. A test now checks that every cited path resolves against one of the two
legitimate bases.

**Turn budget was below the floor.** `--max-turns` counts assistant messages,
not tool calls, so the 8-turn cap allowed only about four tool calls. The
writer's minimum honest workflow (read slice, search corpus to dedupe, read
template, write the note, write the entity sidecar, `reflect add`, summarize)
is about seven, so every real run hit max_turns and wrote nothing while still
costing around $0.60. Raised the default to 16, which completes with headroom:
a measured run wrote its learning in 12 turns. Still overridable via
`REFLECT_DRAIN_MAX_TURNS`.

Together these make the drain capture end to end at stock config: a real run
at the new default recorded `ok` in 12 turns with a learning written to the
corpus. The path fix alone does not fit under 8 turns, and the cap alone still
wastes turns hunting, so both ship together.

**Wall-clock cap raised too.** `REFLECT_DRAIN_TIMEOUT` went 180s to 300s
alongside the turn bump. If the wall-clock cap sits below the turn budget's
worst case, a run that should stop cleanly at max_turns instead gets SIGTERMed
mid-write and quarantined to the poison file. The measured 16-turn write ran
about 111s, so 300s keeps turns the binding limit.

**Codex path resolution.** The reflect/corpus skills anchor their resources on
`${CLAUDE_PLUGIN_ROOT}`, which the Claude runtime sets but Codex does not. The
Codex adapter now rewrites those anchors to the installed umbrella layout when
it copies each SKILL.md, so a Codex drain resolves the same files instead of
hunting. Covered by an adapter test that installs and checks every rewritten
path resolves across all installed skills. Known limitation: only SKILL.md
bodies are rewritten, so a copied non-SKILL resource file that itself cites the
anchor keeps it literal under Codex (today only a human-facing hooks/README.md
does, which the model never dereferences). Copilot and Hermes accept the
destination argument but do not rewrite yet; the same treatment applies.

## [5.2.1] - 2026-07-15 - Drain outage: skills never registered

Patch. Packaging + observability. The drain had captured **nothing since
04 Jul**: it ran on schedule, exited clean, and logged `outcome: ok,
tokens: 0` every time. Two independent defects.

**The outage.** 5.1.0 dropped the `skills` array from the root
`.claude-plugin/plugin.json`, on the theory that skills auto-discover. They
only auto-discover at `<plugin-root>/skills/`, and reflect keeps its skills at
`<plugin-root>/plugin/skills/`. The plugin therefore registered **Skills (0)**
while its 13 hooks kept loading normally, so recall and enqueue looked healthy
while every `claude -p "/reflect ..."` the drain issued came back
`Unknown command: /reflect`. Restored the array (all 10 skills; the pre-5.1.0
array listed only 7 and predated the `reflect-status` -> `status` rename).

**The reason it hid for 11 days.** An unresolved command makes `claude -p`
exit 0 with no turns. The drain scored that `ok`, and `ok` drops the entry from
the queue, so each no-op run discarded its transcript unharvested.

A zero-turn run is now `fail_unknown_command`. It is treated as an
install-level fault rather than a transcript-level one: the drain aborts the
run and leaves the queue **fully intact**, with no per-entry retry bump. That
distinction matters. Charging the fault to each entry's retry budget would
archive the whole queue to `poison-reflections.jsonl` within 3 drains (roughly
40 minutes at the default debounce), and for `skill_refresh` entries, whose
retry key is a long-lived `SKILL.md` path that is never reset, it would kill
that skill's refresh permanently.

Both paths are covered by tests that drive the real drain against a stub
`claude` and fail against the old code, including a five-consecutive-drain
outage that must not consume the queue. No drain prompt or command form
changed: `/reflect` was correct all along.

Also aligns all four plugin manifests on one version, with a parity test.

## [5.2.0] — 2026-07-10 — Persistent model daemon (recall RAM fix)

Minor. Engine. Every `reflect search/embed/rerank` used to cold-boot torch
and load both neural models per process (~3.5 GB RSS, 10–30 s); session-start
recall fans several out at once across parallel sessions, OOM-ing 8 GB boxes.
Models now load once in an auto-spawned unix-socket daemon; CLI calls are
millisecond clients with a locked in-process fallback.

### Added

- `reflect_kb.model_daemon`: stdlib-only unix-socket daemon serving
  embed/rerank, auto-spawned on first use, one per (user, model pair, TMPDIR).
  Serial, spawn-race safe (spawn flock), exit unlink gated on socket-inode
  ownership, busy is never mistaken for dead.
- Env knobs: `REFLECT_NO_DAEMON=1` (always in-proc),
  `REFLECT_IDLE_TIMEOUT` (daemon idle-exit seconds, default 1800, 0 = never),
  `REFLECT_DAEMON_TIMEOUT` (client per-request seconds, default 120).
- Single-flight flock caps concurrent in-process model loads at one when the
  daemon is unavailable; released on load failure so a degraded process can't
  starve the box.

### Changed

- Warm recall: embed/rerank round-trip ~0.2 s vs 7.5 s cold; 4 parallel
  recalls share one ~0.2 GB-RSS daemon instead of 4 × 3.5 GB cold boots.
- nano-graphrag's async embedding path no longer blocks the event loop
  (socket/encode moved to a worker thread); daemon-served vectors are
  float32 for dtype parity with in-process encoding.
- Model-name defaults live in `model_daemon` as the single source shared by
  the daemon key, client guard, and both loaders.

No hook or skill interface changes. Upgrade the engine to activate:
`uv tool install --upgrade --torch-backend cpu
'git+https://github.com/stevengonsalvez/ainb-reflect-memory.git[graph]'` —
Claude Code plugin updates via the marketplace ref; Codex / Copilot users
re-run `python3 plugin/adapters/codex/codex_adapter.py install` /
`python3 plugin/adapters/copilot/copilot_adapter.py install` from the updated
checkout (hooks/skills unchanged this release, so re-running is optional).

## [5.1.1] — 2026-07-06 — CPU torch install guidance

Patch. Docs only. The `[graph]` extra pulls `sentence-transformers → torch`,
which defaults to the CUDA build (~5GB of `nvidia-*` wheels) and fails on small
disks with `No space left on device`. reflect embeds on the CPU, so every
documented install command now pins `--torch-backend cpu` (~1.5GB).

### Changed
- Install hints across `plugin/README.md`, the two "reflect CLI missing"
  messages in `reflect-drain-bg.sh`, and the `status`/`ingest` skill docs now
  use `uv tool install --torch-backend cpu …`; a GPU escape-hatch note is added.
- Dropped the obsolete `llvmlite`/`nano-graphrag --no-deps` workaround note —
  the reflect-kb dep floors (`llvmlite>=0.44`, `numba>=0.61`) make plain
  `[graph]` resolve on py3.11–3.14. No hook behavior changes (hint text only).

## [5.0.4] — 2026-06-28 — Drain watchdog and timeout unjam

Patch. Background drain could appear jammed when heavyweight `/reflect`
writer calls timed out or hit `max_turns`; stale harness-installed hook copies
could also keep retrying terminal entries after source was fixed.

### Fixed
- Timeout/no-output drain calls are quarantined after the configured timeout
  retry budget instead of staying at the head of the queue.
- `terminal_reason=max_turns` is treated as terminal partial progress and
  removed from the queue, preventing repeated re-spend on giant sessions.
- Retryable failures rotate to the queue tail so one bad transcript cannot
  block younger entries.
- Codex installs overwrite stale physical copies of the drain hook.

### Added
- `reflect-maintenance-watch.sh` and `com.reflect.maintenance.plist` surface
  stale ingest, stale drain locks, long-running drains, and missing launchd
  timers through `reflect errors`, which the statusline ERR row already reads.
- Structural tests for the maintenance launchd template and watchdog behavior.

## [5.0.3] — 2026-06-22 — Slash commands resolve (drop double `reflect:` prefix)

Patch. Manual reflect slash commands were unreachable: the statusline badge
and docs said `/reflect:errors-ack`, but the command registered as
`/reflect:reflect-errors-ack` → "Unknown command".

### Fixed
- Skill `name:` fields carried a redundant `reflect:` prefix (e.g.
  `name: reflect:errors-ack`). Claude namespaces plugin skills as
  `reflect:<name>`, so the prefix doubled to `reflect:reflect-errors-ack`.
  Dropped the prefix on all 7 affected skills (recall, ingest, consolidate,
  cost, errors-ack, export, slots) → they now resolve as the documented
  `/reflect:<name>` (matches the statusline badge). Verified via
  `claude plugin details` (no `reflect:reflect-*` remain).

## [5.0.2] — 2026-06-22 — Hooks register on whole-repo install; recall healed

Patch. After the standalone-repo restructure, **no reflect lifecycle hooks
fired** in real Claude sessions (recall, drain, mini-learning, reflect-enqueue,
pre-compact). Skills still loaded via auto-discovery, masking it.

### Fixed
- **Hooks not registered.** The marketplace installs reflect as a whole-repo
  clone, so `CLAUDE_PLUGIN_ROOT` resolves to the repo/version-root, and Claude
  reads hooks only from `<root>/.claude-plugin/plugin.json` — which didn't exist
  at the root (the hooks manifest was nested under `plugin/`). Added a root
  `.claude-plugin/plugin.json` declaring all skills + hooks with
  `${CLAUDE_PLUGIN_ROOT}/plugin/...` paths so the lifecycle hooks register and
  fire. Verified in real tmux sessions across 3 repos (all 5 hooks fire; recall
  injects matching learnings).
- **Recall starved by empty shards.** `resolve_kb_root` now falls back to the
  global KB when a per-project/branch shard has no docs/index (sharding design
  unchanged; `RECALL_GLOBAL` still an override).
- **Cold model-load timeout.** Recall hooks pin `HF_HUB_OFFLINE`/
  `TRANSFORMERS_OFFLINE` (models cached locally) and use a configurable
  `REFLECT_RECALL_TIMEOUT` (default 30s) so the ~16s cold load no longer blows
  the old 10s timeout and return empty.

## [5.0.1] — 2026-06-20 — Hook hardening: force `uv --script`

Patch. All lifecycle hooks now invoke `uv run --script` instead of `uv run`,
across the Claude (`.claude-plugin/plugin.json`), Codex (`codex-hooks.json`),
and Copilot (`copilot-hooks.json`) manifests.

### Fixed
- Hooks no longer fail with `No requires-python value found in the workspace` /
  exit 2 when the session's working directory contains a `pyproject.toml` that
  lacks `requires-python`. `uv run <script>` could drop into project/workspace
  mode and ignore the script's own PEP 723 metadata; `--script` forces uv to
  treat the file as a self-contained script every time, independent of cwd.

## [5.0.0] — 2026-06-20 — Standalone repo + tagged releases

Major bump marking the plugin's move to its own repository
(`stevengonsalvez/ainb-reflect-memory`) and the switch to **tagged, pinned
releases**. Functionally a continuation of 4.1.x — no runtime behavior change —
but the install lineage and source-of-truth changed, hence the major.

### Changed
- Plugin now lives in `stevengonsalvez/ainb-reflect-memory` (`plugin/` subdir),
  no longer under the `agents-in-a-box` monorepo.
- The `agents-in-a-box` marketplace entry for `reflect` redirects here via a
  GitHub source pinned to a release tag (`source.ref`), so existing
  `reflect@agents-in-a-box` installs keep working — they just resolve to the
  pinned tag instead of a stale local path.

### Added
- **Automated releases** (`.github/workflows/release.yml`): merging a
  `plugin.json` version bump to `main` auto-tags `vX.Y.Z`, cuts a GitHub
  Release, and propagates the new tag into the `agents-in-a-box`
  marketplace `reflect.source.ref` (direct push).

## [4.1.0] — 2026-06-17 — Recall upgrade (57 ports)

Minor bump for the recall-upgrade campaign (PR #248): **57 features ported** from
Hindsight, ByteRover, agentmemory, and claude-mem into the recall layer, each
shipped with a real-engine behavioral proof
(`reflect-kb/tests/eval/behavioral/proofs/`). Additive and backward-compatible —
every new arm/signal is gated by a `RECALL_*`/`REFLECT_*` env knob that defaults
off or to the pre-4.1 behavior, and the DB schema migration is additive
(`CREATE TABLE IF NOT EXISTS` on first connection). No existing 4.0 install
breaks; the retrieval improvements are live out of the box.

### Added — retrieval / inject
- **Graph-expansion arm** (R1, `RECALL_GRAPH_ARM`), **cross-encoder rerank** (R2,
  `RECALL_CROSS_ENCODER`, lazy `sentence-transformers` — degrades to the legacy
  formula if absent), **MMR diversity** (R3, `RECALL_MMR`), **token-budget
  retrieval** (R4, `REFLECT_RECALL_MAX_TOKENS`), **temporal arm + query-date
  parsing** (R5/R6, `RECALL_TEMPORAL`), **OOD relevance gate** (R7,
  `--min-overlap`), **bounded multiplicative boosts** (R8, `RECALL_*_ALPHA`),
  **fuzzy cache tier** (R9), **3-tier hierarchical inject + forced-grounding
  short-circuit** (R10/R11, `REFLECT_TIERED_INJECT`), **per-arm calibrated
  thresholds** (R12, `reflect calibrate-thresholds`), **auto-skill-refresh +
  per-skill staleness** (R13/R14), **per-project sharding** (R15), **project
  affinity** (R16), **skills index** (R20), **staged 3-layer recall** (M1).
- See **`docs/retrieval-features.md`** for each feature with a worked example and
  the counterfactual.

### Added — storage / signals / consolidation / open-domain
- Storage: structured drain fields (S1), typed causal links (S2), numeric
  confidence (S3), provenance/proof-count (S4), belief revision (S5), history
  snapshots (S6), chunk-hash dedup (S7), doc→chunk→learning grouping (S8),
  volatile-signals sidecar (S9), write-validate-retry (S10).
- Signals: cross-turn contradiction (SG1), git-event capture (SG2, post-commit
  hook), idle trigger (SG3, launchd), test-outcome (SG4), tool-loop detect
  (SG5), knowledge-gap (SG6), todo-completion (SG7), permission capture (SG8).
- claude-mem: writer breaker (M2), quota-aware abort (M3), pluggable modes (M4),
  commit verification (M5), privacy stripping (M6), corpus Q&A (M7,
  `/reflect:corpus`), token economics (M8).
- agentmemory: pinned slots (A1), bitemporal edges (A2), per-row TTL (A3),
  followup-rate diagnostic (A4), synthetic no-LLM compression (A5), branch-aware
  isolation (A6).
- Open-domain: observations layer (O1), conventions doc (O2), persona fields
  (O3). Consolidation: semantic dedup (C1), auto-consolidation (C2), graph
  maintenance (C3), lifecycle events (C4), KB export/import (C5).

### Infrastructure
- **DB schema**: 14 new `reflect.db` tables (auto-migrated, additive).
- **New `reflect.db` is migrated transparently** on first connection — no manual
  migration step for existing installs.
- **Pre-merge review fixes**: depth-aware `<private>` stripping (M6 nested-tag
  leak), corpus date-filter validation (M7), R14 staleness applied to the inject
  tier, `validate_sidecar` degrades as a library instead of `sys.exit`.

### Activation notes (features that need a one-time wiring step)
- **SG2 git-event capture** needs the post-commit hook installed per repo (see
  Install below). **SG3 idle** and the other launchd timers load via their
  `launchd/*.plist` INSTALL blocks. **S8** document-grouping persists once the
  drain calls the chunk-record step.

## [4.0.0] — 2026-05-31 — Cost rearchitecture

Major bump for the drain cost rearchitecture (W1–W5). Triggered by an incident:
a single background `/reflect` drain run burned **41.5M tokens in 9.6 min
(~$713)** for **zero net-new learnings** — it handed a 123K-token transcript to
an Opus agent that roamed for 223 turns, the same transcript was reflected 16×,
and the daily cap was blown 20→61. A 30-day backfill showed reflect was burning
~1.2B tokens / 446 runs / ~$7k, almost all on Opus.

> Note: `4.0.0` was previously sketched for the "universal cross-harness
> install" effort (see `docs/design-records/2026-04-23-v4-universal-install-spec.md`);
> that effort now targets **5.0.0**.

### Added
- **`reflect cost` CLI** (`scripts/reflect_cost.py`) — drain spend by
  day/transcript/model/outcome with the cached-vs-uncached token split,
  outlier flagging, and an approximate per-model $ estimate.
- **`/reflect:cost` sub-skill** (`skills/cost/`) — slash-command wrapper over
  the cost reporter: parses a window (default 1 day), renders the
  cached/uncached/io split by outcome+model+transcript, and falls back to the
  backfill when historical events predate the v4 token envelope.
- **`scripts/backfill_costs.py`** — reconstruct the cost timeline from existing
  `~/.claude/projects` logs into a separate `drain-cost-backfill.jsonl`.
- **Enqueue skip-gate + dedup** (`scripts/reflect_gate.py`) — $0 regex over a
  transcript's dialogue: skips reflect-on-reflect / no-signal / clean sessions
  and anything already queued or processed.
- **Cascade** (`scripts/reflect_cascade.py`) — gate + slice the transcript to
  just signal-bearing windows (~10× smaller) before `/reflect`.
- **graphml self-heal** (`scripts/graphml_repair.py`) — validate + repair the
  doubled-close-tag corruption that caused the incident's rabbit hole; run
  before reindex.
- **`scripts/regate_backlog.py`** — re-gate the existing pending queue (a real
  dry-run collapsed 114 entries → 13).
- **Weekly Opus synthesis** (`scripts/reflect_synthesis.py`) + **launchd
  templates** (`launchd/com.reflect.{drain,synthesis}.plist`).
- **Cost-event envelope** — `drain-cost.jsonl` now records tokens, cost, turns,
  model, and the input/output/cache_read/cache_creation split per run.

### Changed
- **Default drain model is now `sonnet`** (was Opus / unset) via
  `REFLECT_DRAIN_MODEL`. Opus is reserved for rare escalation + weekly synthesis.
- **Hard caps tightened**: `--max-turns` 25 → **8**, per-entry timeout 600s →
  **180s**, plus a **post-hoc token-budget poison** (`REFLECT_DRAIN_TOKEN_MAX`,
  default 2M) so a completed-but-expensive run can never be retried.
- **Atomic `mkdir` lock** replaces the check-then-write PID file (the race that
  let concurrent spawns each pass the daily cap). Daily cap now **sums the
  `entries` field** so $0 skips never consume budget.
- **Debounce** (`REFLECT_DRAIN_DEBOUNCE_SEC`, default 600) collapses a burst of
  session starts to one drain.
- **Neutral cwd** (`REFLECT_DRAIN_CWD`, default `$HOME`) — the drain no longer
  runs `/reflect` inside whatever repo triggered it.
- Producers (`precompact_reflect.py`, `stop_reflect.py`) run the gate before
  enqueue.
- `DRY_RUN` is now side-effect-free (no longer triggers a real reindex).

### Removed / Retired
- **SessionStart surfacer** (`sessionstart_drain_reflections.py`) retired to a
  no-op. It was never wired in `plugin.json`; the background drainer is the sole
  queue consumer (ends the dual-consumer queue pollution).

### Added (env vars)
`REFLECT_DRAIN_TIMEOUT` · `REFLECT_DRAIN_TOKEN_MAX` · `REFLECT_DRAIN_MODEL` ·
`REFLECT_DRAIN_DEBOUNCE_SEC` · `REFLECT_DRAIN_CWD` · `REFLECT_DRAIN_CASCADE` ·
`REFLECT_DISABLED` (kill switch) · `REFLECT_DRAIN_SKIP_REINDEX` (tests).

### Deferred
- Full sqlite-queue migration — W2 dedup (path + processed-set) and W4
  signal-hash already deliver idempotency in practice; the sqlite rewrite is
  robustness polish at the highest migration risk, tracked as a follow-up.

## [3.6.0] and earlier

See `docs/design-records/` for frozen plans (v3.2 single-PR, v4 universal
install) that informed earlier evolution.
