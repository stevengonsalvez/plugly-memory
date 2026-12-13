# Rename migration: plugly-memory

The product, Python distribution, executable, native plugin and marketplace use
`plugly-memory`. Existing `reflect` executable calls remain supported.
Python imports stay `reflect_kb`; canonical imports use `plugly_memory`.

## Compatibility contracts

Existing installs retain their memory and runtime state. Do not move or delete
`~/.reflect`, `~/.learnings`, `~/.claude/global-learnings`, user-selected KB paths,
`REFLECT_*` variables, `GLOBAL_LEARNINGS_PATH`, `reflect.toml`, Postgres tables,
queue files, locks or persisted event identifiers during rename. Legacy launchd labels remain active until explicitly replaced with canonical templates.
These are storage and integration contracts, not product branding.

The `reflect-kb-frontmatter` pre-commit ID and `reflect-kb` Nix output remain
aliases. Existing hook script filenames and the statusline timeline path remain
valid. Historical design records, benchmark reports and released versions retain
the names used when written. Browser storage keys and HTTP headers stay compatible.

## Platform install notes

Read this before step 3. The uninstall in step 3 removes the `reflect` command, and if
the install in step 4 then fails the machine has no `reflect` until it is fixed. Pick
the row for your machine first and run the matching command in step 4.

| Machine | Python | Torch flag | Extra |
|---|---|---|---|
| Linux x86_64 | `--python 3.13 --managed-python` | `--torch-backend cpu` | none |
| macOS Apple Silicon | `--python 3.13 --managed-python` | none (PyPI torch is fine) | none |
| macOS Intel (x86_64) | `--python 3.12 --managed-python` | none | constraints file, below |

- **Needs uv 0.6 or newer** (`uv --version`; update with `uv self update`). Older uv
  rejects `--torch-backend` with a usage error.
- **Use `--python 3.13 --managed-python`, not the default.** uv's default Python 3.14 has
  no `gensim` wheel and the source build fails. `--python 3.13` alone may pick a
  matching system interpreter, and a system Python without headers fails building
  `hnswlib` (`Python.h` not found). `--managed-python` makes uv use or download its own
  interpreter, which ships the headers.
- **`--torch-backend`:** drop it if your uv rejects it (see above). On macOS drop it:
  Apple Silicon PyPI torch is the right build. Dropping it on Linux pulls the CUDA
  wheels (about 4 GB); `UV_TORCH_BACKEND=cpu` is the equivalent env form.
- **Intel macOS stops at torch 2.2.x**, so newer pins do not resolve. Constrain them,
  or `llvmlite` fails to build and `sentence-transformers` fails to import with
  `NameError: name 'nn' is not defined`:

  ```bash
  c=$(mktemp) && printf '%s\n' 'llvmlite<0.45' 'numba<0.62' 'transformers<4.48' 'numpy<2' > "$c" &&
    uv tool install --upgrade --python 3.12 --managed-python --constraints "$c" \
      'git+https://github.com/stevengonsalvez/plugly-memory.git[graph]'
  rm -f "$c"
  ```

## Existing machine transition

1. Save existing package source and version, enabled plugin identities and adapter
   settings. Back up hook configuration before changing registration.
2. Stop scheduling old capture hooks before enabling new registration. Let any
   active drain finish; never remove its lock or queue to force migration.
3. Check the [platform install notes](#platform-install-notes) first. Then uninstall
   the old Python tool distribution (`uv tool uninstall reflect-kb`)
   before installing the new one. Both distributions own the `reflect` alias,
   so do not install both into one tool directory. Reinstall from the prior
   source/version to roll back if the replacement fails.

   **Uninstall `reflect-kb` first, then install `plugly-memory`. Never upgrade in
   place.** Both wheels write `reflect_kb/` and the `reflect` command, so with the old
   0.3 wheel still installed, an installer can write the engine and then remove 0.3 by
   its own file list, deleting the engine's files. None of `reflect-kb`, `plugly-memory`
   or `ainb-reflect-memory` is published on PyPI (404 for each, checked 2026-12-12), so
   installs come from git sources and the order above is the supported path. `uv tool`
   environments are isolated per tool, so uninstall then install is clean.

   If an in-place upgrade already happened and `reflect` or `import reflect_kb` fails,
   repair it in the affected environment (the git source is the only source, nothing is
   on PyPI): `pip uninstall reflect-kb`, then
   `pip install --force-reinstall 'git+https://github.com/stevengonsalvez/plugly-memory.git'`
   (`uv tool uninstall reflect-kb`, then
   `uv tool install --force 'git+https://github.com/stevengonsalvez/plugly-memory.git'`).
   The CLI lookup, the drain's missing-CLI warning and a failed reindex print this
   command when both distributions claim `reflect_kb` or the package is missing while
   `plugly-memory` is installed.

   `packaging/reflect-kb-bridge` builds `reflect-kb` 0.4.0, which depends on
   `plugly-memory==0.4.0` and ships no files. It exists only so a tool that still
   *requires* `reflect-kb` resolves to the engine; it does not make an in-place upgrade
   safe. Keep its version and pin equal to the engine version (a test enforces it).
4. Install the canonical distribution from the renamed repository:

   ```bash
   uv tool install --upgrade --python 3.13 --managed-python --torch-backend cpu \
     'git+https://github.com/stevengonsalvez/plugly-memory.git[graph]'
   plugly-memory --version
   reflect --version
   "$(uv tool dir)"/plugly-memory/bin/python -c 'import sentence_transformers, reflect_kb'
   ```

   That is the Linux x86_64 form. On macOS drop `--torch-backend cpu`; on Intel macOS
   use the constraints command in the platform notes. The last line prints nothing on
   success and uses uv's own tool directory, so it works with a custom `UV_TOOL_DIR`
   or XDG layout (on Windows the interpreter is `Scripts\python.exe` in that
   directory). An `ImportError` or `NameError` means the engine is broken even if
   `reflect --version` works. Block A below repeats this check and stops if it fails.

5. Native Claude users install the replacement first, so a failed install
   leaves the legacy plugin working, then retire the legacy registration in
   two blocks. Only one identity may own capture hooks.

   Block A: check the engine, install the replacement, disable every active legacy
   id. It runs in a subshell and stops at the first failing command, so a failed
   engine check or install never reaches the disables, and a failed disable stops
   the rest. It disables only ids that `claude plugin list` shows as installed.

   ```bash
   (
     set -e
     "$(uv tool dir)"/plugly-memory/bin/python -c 'import sentence_transformers, reflect_kb'
     claude plugin marketplace add stevengonsalvez/plugly-memory
     claude plugin install plugly-memory@plugly-memory
     installed=$(claude plugin list)
     for id in reflect@ainb-reflect-memory plugly-memory@ainb-reflect-memory \
               reflect-learning@agents-in-a-box reflect@agents-in-a-box; do
       if printf '%s\n' "$installed" | grep -qF "$id"; then claude plugin disable "$id"; fi
     done
   )
   ```

   Check the exit status (`echo $?` right after) before moving on: non-zero means
   something stopped. The `grep` assumes `claude plugin list` prints each id as
   `name@marketplace`; if your version prints another shape, disable the installed
   legacy ids by hand.

   Block B: after a fresh session confirms the new plugin works, uninstall
   the legacy ids you disabled, then remove their marketplace.

   ```bash
   (
     set -e
     installed=$(claude plugin list)
     for id in reflect@ainb-reflect-memory plugly-memory@ainb-reflect-memory \
               reflect-learning@agents-in-a-box reflect@agents-in-a-box; do
       if printf '%s\n' "$installed" | grep -qF "$id"; then claude plugin uninstall "$id"; fi
     done
     claude plugin marketplace remove ainb-reflect-memory
   )
   ```

   The marketplace is removed only if every uninstall succeeded.

   Leave the `agents-in-a-box` marketplace in place: it can host other plugins.

   Roll back before block B: disable `plugly-memory@plugly-memory`, then
   re-enable whichever legacy id you disabled in block A
   (`reflect@ainb-reflect-memory`, `plugly-memory@ainb-reflect-memory`,
   `reflect-learning@agents-in-a-box`, `reflect@agents-in-a-box`, or any mix),
   and only those: do not enable an id that block A did not disable.
   After block B the `@ainb-reflect-memory` ids cannot be reinstalled from this
   repo (its marketplace is now named `plugly-memory`), so verify first.
   Account for other installed marketplace identities, such as ai-coder-rules,
   before enabling the replacement.
6. Inspect the machine before changing adapter registration:

   ```bash
   plugly-memory migrate inspect
   ```

   The packaged `migrate apply` command supports Codex, Copilot and Hermes.
   For example, Codex users run:

   ```bash
   plugly-memory migrate apply --harness codex
   ```

   Snapshots and transaction journals live under `~/.reflect/rename-migrations`.
   Repeat apply is safe; rollback refuses to overwrite later edits. Use the
   returned transaction identifier with `migrate rollback` to restore a saved
   transaction. Only adapter skills and hook settings are migrated. Claude
   registry entries, launchd jobs and git wrappers remain operator-managed.
   Unrelated user hooks remain intact. Native Codex and APM
   users explicitly remove their previous package registration before installing
   the canonical identity. Do not combine adapter and native hooks for one harness.
7. APM package output is `build/apm/plugly-memory`; the old build marker
   remains recognized when rebuilding an owned legacy output directory.
8. Restart harness sessions and verify one SessionStart recall, one Stop enqueue,
   one drain, one ingest, and unchanged note counts. Check errors and statusline.

## Repository and release cutover

Code changes alone do not rename the GitHub repository or deploy its Pages site.
Before publishing a migration release:

1. Rename `stevengonsalvez/ainb-reflect-memory` to
   `stevengonsalvez/plugly-memory`; update local remotes and repository
   homepage. Confirm old clone URLs and new URLs resolve as intended.
2. Release plugin `6.0.0` across all four plugin manifests and engine `0.4.0`
   after migration acceptance passes. These remain separate version streams.
3. Review downstream `ai-coder-rules` marketplace changes. The release workflow
   accepts exactly one old or new plugin entry, updates its canonical name, source
   repository and tag, and records a `renames` mapping. Duplicate entries fail.
   It does not rewrite third-party installs or migrate already enabled hooks.
4. Deploy docs at `/plugly-memory/`. Old GitHub Pages URLs require a
   separately verified redirect strategy; repository URL redirects alone do not
   establish Pages continuity. Keep old published links working until transition.
5. Update agents-in-a-box bootstrap, external statusline/plugin lookup code,
   pinned marketplace consumers, bookmarks and installation automation.
   Those repositories and installed copies are outside this change.
6. Confirm any public package registry name availability before publishing there.
   This change does not publish a registry package, release, site or marketplace.

## Rollback and acceptance

Disable new hook registration before restoring old registration. Reinstall the
previous package source/version and restore backed-up adapter settings. Because
state paths and schemas stay stable, rollback needs no data conversion.

Validate canonical and alias commands against the same KB; install, reinstall
and uninstall adapters in disposable homes; preserve unrelated hook entries;
prove one enqueue and one drain across old/new transition; build docs and check
links; build APM and run install tests; check every manifest and packaged asset.

## Canonical scheduler templates

The five `plugin/launchd/com.plugly-memory.*.plist` templates provide canonical job labels. Legacy `com.reflect.*` templates remain compatibility inputs. On macOS, unload each exact old label before loading its rendered replacement; never enable both sets. The canonical maintenance template checks canonical drain and maintenance labels. Linux validation parses templates but does not establish launchd runtime behavior.

For the 6.x plugin the cache layout is
`~/.claude/plugins/cache/plugly-memory/plugly-memory/<version>`, with no `plugin/`
subdirectory. That directory is the `PLUGIN_ROOT` the templates expect
(`{{PLUGIN_ROOT}}/hooks/...`, `{{PLUGIN_ROOT}}/launchd/...`).

A version-pinned `PLUGIN_ROOT` breaks on every plugin update: the old version
directory goes away and the job exits 127. The script therefore renders the plists
against a stable symlink, `~/.plugly-memory/plugin-root`, pointing at the newest
version directory (numeric version order, not mtime).

Run `plugin/launchd/migrate-launchd.sh` (macOS only) after the plugin install in
step 5 succeeded. It replaces only the jobs this machine actually ran:

```bash
cache=~/.claude/plugins/cache/plugly-memory/plugly-memory
latest=$(for d in "$cache"/*/; do [ -d "$d" ] && basename "$d"; done | sort -t. -k1,1n -k2,2n -k3,3n | tail -1)
[ -n "$latest" ] && bash "$cache/$latest/launchd/migrate-launchd.sh"
```

What it guarantees:

- **One run at a time.** A kernel lock (`flock` through `perl`, both on stock macOS) is
  keyed to your launchd user domain, not to any directory option, and is held for the
  whole run, rollback included. It dies with the process, so there is no stale lock.
- **Validates first.** The version directory needs `hooks/` and all five
  `launchd/com.plugly-memory.*.plist` templates; `launchctl print-disabled` must
  succeed; and the loaded state of every involved label must be known (a failed
  `launchctl print` is not read as "not loaded"). A legacy job that is loaded but has
  no plist in `~/Library/LaunchAgents`, a legacy plist that is a symlink, a canonical
  label that is already loaded, a backup directory that is or sits inside
  `LaunchAgents` (aliases included), and paths containing control characters all stop
  the run with nothing changed. Path options are made absolute.
- **Renders safely.** Each replacement is rendered with XML escaping (no `sed`, so `&`,
  `\` and `|` in a path are safe) and checked with `plutil -lint` before any job or
  file is touched.
- **Only labels that exist.** A `com.reflect.<name>` job counts if its plist is in
  `LaunchAgents` or it is loaded. A canonical job is never started for a legacy twin
  you did not run (`synthesis`, `idle`, `forget` stay off unless they were in use).
- **Keeps each job's state.** Per label it snapshots whether the legacy job was loaded
  and its launchd override (unset, disabled or enabled). A disabled legacy job stays
  disabled and its replacement is installed disabled and never started; a stopped job
  is not started. Overrides are written only when needed and restored from the
  snapshot. launchd has no way to unset an override, so a replacement disabled to mirror
  a disabled legacy job stays disabled after rollback (its plist is moved out anyway).
- **Confirms before it moves anything.** Immediately before a job's plist is removed
  or moved, the job is confirmed absent from launchd. If it will not unload, or its
  state cannot be read, the plist is left alone and the run stops.
- **Restorable.** Legacy plists are copied to `~/.plugly-memory/launchd-legacy` (a
  private directory). A versioned, strictly validated manifest records the SHA-256 of
  each backup, the user domain, the plugin link's previous target and a per-label
  journal (`pending`, `cutover`, `done`, `restored`). Backups and the journal are
  flushed with `sync` before a live plist is removed (best effort on macOS). If a
  replacement fails to bootstrap, that label is restored and verified and the run
  stops, naming any labels already migrated. If that recovery itself fails the run
  exits 3 and keeps the manifest; `--rollback` finishes the job once the cause is fixed.

To undo, run the same script with `--rollback`. It refuses (exit 3, manifest and
files untouched) if the manifest is malformed, from an older version of the script, or
written for a different `LaunchAgents` directory or user id, or if a backup or live
legacy plist no longer matches its recorded digest. Otherwise, for each label it cut
over, it boots out the canonical job (confirming it is gone), moves its plist out of
`LaunchAgents` into `~/.plugly-memory/launchd-legacy/canonical`, restores the legacy
plist and the canonical label's override, and restarts the legacy job only if it was
running before. Labels it never reached, or already restored, are skipped. It points
the plugin link back to its previous target, unless someone has repointed it since. A
completed migration blocks a second run until you roll back.

```bash
cache=~/.claude/plugins/cache/plugly-memory/plugly-memory
latest=$(for d in "$cache"/*/; do [ -d "$d" ] && basename "$d"; done | sort -t. -k1,1n -k2,2n -k3,3n | tail -1)
[ -n "$latest" ] && bash "$cache/$latest/launchd/migrate-launchd.sh" --rollback
```

After a plugin update, repoint the stable link (the rendered plists do not change):

```bash
cache=~/.claude/plugins/cache/plugly-memory/plugly-memory
latest=$(for d in "$cache"/*/; do [ -d "$d" ] && basename "$d"; done | sort -t. -k1,1n -k2,2n -k3,3n | tail -1)
[ -n "$latest" ] && [ -d "$cache/$latest/launchd" ] && ln -sfn "$cache/$latest" ~/.plugly-memory/plugin-root
```

Check with `launchctl print gui/$(id -u)/com.plugly-memory.maintenance`. The script is
covered by `tests/test_migrate_launchd.py`, which stubs `launchctl` and `plutil` so it
runs on Linux CI; that proves the script's logic, not real launchd behaviour.

Rollback snapshots are integrity checked before any live path is replaced. Interrupted rollback remains journaled and can be retried with the same transaction ID. Close harness sessions before applying or restoring. Snapshots can contain private skill/configuration content and remain in a private directory; do not commit or upload them.

### Windows behaviour

The adapter starts suspended, joins a Job Object with `KILL_ON_JOB_CLOSE`, and only then resumes, so no descendant can exist before the job does. If the job cannot be created, configured or joined (for example a parent job that forbids nested jobs, as on Windows before 8), the migration aborts and restores the snapshot instead of running the adapter unprotected. Termination of the job is attempted and the job is closed (even when termination fails) under the migration lock on every exit path; if closing fails, `taskkill /F /T` walks the tree as a fallback. Windows cannot fsync a directory and NTFS journals metadata, so the directory fsync steps are POSIX-only and skipped there. These Windows paths are covered by simulated tests only; they have not run on a real Windows host.
