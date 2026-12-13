#!/usr/bin/env bash
# Replace legacy com.reflect.* launchd jobs with the canonical com.plugly-memory.*
# jobs, transactionally, or undo that with --rollback. macOS only at runtime.
#
#   migrate-launchd.sh [--plugin-root DIR] [--plugin-link PATH]
#   migrate-launchd.sh --rollback
#
# Safety contract:
#   * One lock is held for the whole run (migrate or rollback); a second run refuses.
#   * Nothing is touched until the plugin dir is validated, the disabled-state query
#     succeeded, every legacy job has a restorable regular-file plist, no canonical
#     label is already loaded, and every replacement plist is rendered and linted.
#   * Only labels that exist (plist in LaunchAgents, or loaded) are replaced.
#   * Per label, the legacy job's loaded state and enabled/disabled override are
#     snapshotted. A disabled legacy job stays disabled; its replacement is installed
#     disabled. A job that was not loaded is not started.
#   * Legacy plists are backed up with a SHA-256 digest. A job is unloaded and the
#     unload confirmed before its plist is touched.
#   * Progress is journaled per label in the manifest. If a cutover fails, that label
#     is restored and verified; if recovery fails the manifest is kept and the exit
#     status is 3. --rollback leaves labels that were never cut over alone, moves the
#     canonical plists out, restores legacy plists (digest-checked), overrides, loaded
#     state and the previous plugin link.
#
# Test hooks (also usable on odd layouts): --launch-agents DIR, --backup-dir DIR,
# --uid N. Requires bash 3.2+, awk, cmp, mktemp, launchctl, plutil and shasum or
# sha256sum on PATH. Exit: 0 ok, 1 refused or failed (state verified), 2 usage,
# 3 recovery failed (manifest kept, fix and run --rollback).
set -u

NAMES="drain forget idle maintenance synthesis"
OLD=com.reflect
NEW=com.plugly-memory
TAB=$(printf '\t')

ROOT_ARG=
LINK=$HOME/.plugly-memory/plugin-root
LA=$HOME/Library/LaunchAgents
BAK=$HOME/.plugly-memory/launchd-legacy
UID_N=
ROLLBACK=0

die() { printf 'migrate-launchd: %s\n' "$*" >&2; exit 1; }
err() { printf 'migrate-launchd: %s\n' "$*" >&2; }
log() { printf '%s\n' "$*"; }

while [ $# -gt 0 ]; do
  case $1 in
    --plugin-root) [ $# -ge 2 ] || die "--plugin-root needs a value"; ROOT_ARG=$2; shift 2 ;;
    --plugin-link) [ $# -ge 2 ] || die "--plugin-link needs a value"; LINK=$2; shift 2 ;;
    --launch-agents) [ $# -ge 2 ] || die "--launch-agents needs a value"; LA=$2; shift 2 ;;
    --backup-dir) [ $# -ge 2 ] || die "--backup-dir needs a value"; BAK=$2; shift 2 ;;
    --uid) [ $# -ge 2 ] || die "--uid needs a value"; UID_N=$2; shift 2 ;;
    --rollback) ROLLBACK=1; shift ;;
    -h|--help) sed -n '2,/^set -u/p' "$0" | sed '$d'; exit 0 ;;
    *) printf 'migrate-launchd: unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

# Absolute paths only: relative or option-like values must never reach file commands
# or be embedded in a service definition.
abspath() { case $1 in /*) printf '%s' "$1" ;; *) printf '%s/%s' "$PWD" "$1" ;; esac; }
for v in LINK LA BAK; do
  eval "cur=\$$v"
  case $cur in *"
"*) die "$v path contains a newline" ;; esac
  eval "$v=\$(abspath \"\$cur\")"
done
[ -z "$ROOT_ARG" ] || ROOT_ARG=$(abspath "$ROOT_ARG")

command -v launchctl >/dev/null 2>&1 || die "launchctl not found (macOS only)"
command -v mktemp >/dev/null 2>&1 || die "mktemp not found"
[ -n "$UID_N" ] || UID_N=$(id -u)
TARGET=gui/$UID_N

digest() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'
  else return 1; fi
}
digest /dev/null >/dev/null 2>&1 || die "neither shasum nor sha256sum found"

is_loaded() { launchctl print "$TARGET/$1" >/dev/null 2>&1; }

# --- lock: one run at a time, held until exit -------------------------------------
LOCK=$(dirname "$BAK")/.migrate-launchd.lock
TMP=
LOCK_HELD=0
cleanup() {
  [ -z "$TMP" ] || rm -rf "$TMP"
  if [ "$LOCK_HELD" = 1 ]; then rm -f "$LOCK/pid"; rmdir "$LOCK" 2>/dev/null; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

mkdir -p "$(dirname "$LOCK")" || die "cannot create $(dirname "$LOCK")"
if ! mkdir "$LOCK" 2>/dev/null; then
  holder=$(cat "$LOCK/pid" 2>/dev/null || true)
  [ -n "$holder" ] || die "lock $LOCK exists without a pid; remove it if no run is active"
  kill -0 "$holder" 2>/dev/null && die "another run holds $LOCK (pid $holder)"
  # Stale lock: claim it by atomic rename so only one racer wins.
  mv "$LOCK" "$LOCK.stale.$$" 2>/dev/null || die "lock $LOCK is busy"
  rm -f "$LOCK.stale.$$/pid"; rmdir "$LOCK.stale.$$" 2>/dev/null
  mkdir "$LOCK" 2>/dev/null || die "lock $LOCK is busy"
fi
LOCK_HELD=1
printf '%s\n' "$$" > "$LOCK/pid"

# --- helpers --------------------------------------------------------------------
# Exclusive temp file in the destination dir, then rename: never writes through an
# existing destination symlink, never reuses a predictable name.
safe_install() { # src dst
  [ ! -L "$2" ] || { err "refusing to write through symlink $2"; return 1; }
  _t=$(mktemp "$2.XXXXXX") || return 1
  cp -p "$1" "$_t" && mv -f "$_t" "$2" || { rm -f "$_t"; return 1; }
}

manifest=$BAK/manifest

journal() { # name progress
  _t=$(mktemp "$BAK/manifest.XXXXXX") || return 1
  awk -F'\t' -v OFS='\t' -v n="$1" -v p="$2" '$1=="J" && $2==n {$3=p} {print}' "$manifest" > "$_t" &&
    mv -f "$_t" "$manifest" || { rm -f "$_t"; return 1; }
}

# Legacy file state must be exactly what we backed up, or rollback would keep wrong bytes.
verify_legacy() { # name sha
  _live=$LA/$OLD.$1.plist; _bak=$BAK/$OLD.$1.plist
  [ ! -L "$_live" ] || { err "$_live is a symlink; resolve by hand"; return 1; }
  if [ -e "$_live" ]; then
    [ "$(digest "$_live")" = "$2" ] || { err "$_live differs from the backed up bytes; resolve by hand"; return 1; }
  else
    [ -f "$_bak" ] && [ "$(digest "$_bak")" = "$2" ] || { err "backup $_bak is missing or does not match its digest"; return 1; }
  fi
}

# Put one label back to its snapshot. Verified at every step; returns 1 on any failure.
rollback_label() { # name lloaded ldis ndis sha
  _n=$1; _ll=$2; _ld=$3; _nd=$4; _sha=$5
  _old=$OLD.$_n; _new=$NEW.$_n
  verify_legacy "$_n" "$_sha" || return 1
  launchctl bootout "$TARGET/$_new" >/dev/null 2>&1
  if is_loaded "$_new"; then err "$_new is still loaded after bootout"; return 1; fi
  if [ -e "$LA/$_new.plist" ] || [ -L "$LA/$_new.plist" ]; then
    mkdir -p "$BAK/canonical" || return 1
    _d=$(mktemp "$BAK/canonical/$_new.plist.XXXXXX") || return 1
    mv -f "$LA/$_new.plist" "$_d" || { err "cannot move $_new.plist out of $LA"; return 1; }
  fi
  if [ ! -e "$LA/$_old.plist" ]; then
    safe_install "$BAK/$_old.plist" "$LA/$_old.plist" || { err "cannot restore $_old.plist"; return 1; }
  fi
  if [ "$_nd" = 1 ]; then launchctl disable "$TARGET/$_new" >/dev/null 2>&1; else launchctl enable "$TARGET/$_new" >/dev/null 2>&1; fi ||
    { err "cannot restore the launchd override of $_new"; return 1; }
  if [ "$_ll" = 1 ]; then
    launchctl enable "$TARGET/$_old" >/dev/null 2>&1
    if ! is_loaded "$_old"; then
      launchctl bootstrap "$TARGET" "$LA/$_old.plist" && is_loaded "$_old" ||
        { err "$_old did not come back; run: launchctl bootstrap $TARGET $LA/$_old.plist"; return 1; }
    fi
  fi
  if [ "$_ld" = 1 ]; then launchctl disable "$TARGET/$_old" >/dev/null 2>&1; else launchctl enable "$TARGET/$_old" >/dev/null 2>&1; fi ||
    { err "cannot restore the launchd override of $_old"; return 1; }
  return 0
}

restore_link() { # reads the L line of the manifest
  while IFS=$TAB read -r tag lpath had prev; do
    [ "$tag" = L ] || continue
    if [ "$had" = 1 ]; then
      ln -sfn "$prev" "$lpath" || { err "cannot restore $lpath -> $prev"; return 1; }
    elif [ -L "$lpath" ]; then
      rm -f "$lpath" || { err "cannot remove $lpath"; return 1; }
    fi
  done < "$manifest"
}

if [ "$ROLLBACK" = 1 ]; then
  [ -f "$manifest" ] || die "no manifest at $manifest, nothing to roll back"
  while IFS=$TAB read -r tag a _; do
    [ "$tag" = M ] && [ "$a" != "$LA" ] && die "manifest was written for $a, not $LA"
  done < "$manifest"
  # Verify every file first so a conflict cannot leave a half rollback.
  while IFS=$TAB read -r tag n prog ll ld nd sha; do
    [ "$tag" = J ] && [ "$prog" != pending ] && { verify_legacy "$n" "$sha" || exit 1; }
  done < "$manifest"
  fail=0
  while IFS=$TAB read -r tag n prog ll ld nd sha; do
    [ "$tag" = J ] || continue
    if [ "$prog" = pending ]; then log "left $OLD.$n alone (never cut over)"; continue; fi
    if rollback_label "$n" "$ll" "$ld" "$nd" "$sha"; then log "restored $OLD.$n"; else fail=1; fi
  done < "$manifest"
  [ "$fail" = 0 ] || { err "rollback incomplete; manifest kept at $manifest, fix and rerun --rollback"; exit 3; }
  restore_link || exit 3
  mv -f "$manifest" "$manifest.rolled-back" || die "cannot retire manifest"
  log "rollback done; canonical plists moved to $BAK/canonical"
  exit 0
fi

# --- 1. validate the plugin dir ---------------------------------------------------
if [ -z "$ROOT_ARG" ]; then
  cache=$HOME/.claude/plugins/cache/plugly-memory/plugly-memory
  [ -d "$cache" ] || die "no plugin cache at $cache; install the plugin first or pass --plugin-root"
  # Numeric sort on x.y.z (GNU-only version sort is not on every macOS).
  ROOT_ARG=$(for d in "$cache"/*/; do [ -d "$d" ] && basename "$d"; done |
    sort -t. -k1,1n -k2,2n -k3,3n | tail -1)
  [ -n "$ROOT_ARG" ] || die "no version directory under $cache"
  ROOT_ARG=$cache/$ROOT_ARG
fi
ROOT=$(cd "$ROOT_ARG" 2>/dev/null && pwd -P) || die "plugin dir not found: $ROOT_ARG"
[ -d "$ROOT/hooks" ] || die "$ROOT has no hooks/ directory (not a plugin root)"
for n in $NAMES; do
  [ -f "$ROOT/launchd/$NEW.$n.plist" ] || die "$ROOT is missing launchd/$NEW.$n.plist"
done

# --- 2. discover legacy jobs, preflight --------------------------------------------
[ ! -f "$manifest" ] || die "a previous migration manifest exists ($manifest); run --rollback first, or move it away if rolled back by hand"
if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
  die "$LINK exists and is not a symlink; move it away"
fi
if [ -e "$BAK" ] || [ -L "$BAK" ]; then
  [ -d "$BAK" ] && [ ! -L "$BAK" ] && [ -O "$BAK" ] || die "$BAK must be a real directory you own"
fi

# A failed query must abort: an empty snapshot would let a disabled job get an enabled twin.
DISABLED_OUT=$(launchctl print-disabled "$TARGET" 2>/dev/null) ||
  die "launchctl print-disabled $TARGET failed; cannot read disabled state, nothing changed"
is_disabled() { # literal label match, then the value after =>
  printf '%s\n' "$DISABLED_OUT" | grep -F "\"$1\" =>" | grep -Eq '=>[[:space:]]*(disabled|true)'
}

LIST=
for n in $NAMES; do
  old=$OLD.$n; new=$NEW.$n
  have_plist=0; { [ -e "$LA/$old.plist" ] || [ -L "$LA/$old.plist" ]; } && have_plist=1
  loaded=0; is_loaded "$old" && loaded=1
  if [ "$have_plist" = 0 ] && [ "$loaded" = 0 ]; then continue; fi
  [ "$have_plist" = 1 ] ||
    die "$old is loaded but has no plist in $LA, so it cannot be restored; resolve it by hand"
  [ ! -L "$LA/$old.plist" ] && [ -f "$LA/$old.plist" ] ||
    die "$LA/$old.plist is not a regular file; resolve it by hand"
  { [ ! -e "$LA/$new.plist" ] && [ ! -L "$LA/$new.plist" ]; } ||
    die "$LA/$new.plist already exists; run --rollback or move it away"
  ! is_loaded "$new" ||
    die "$new is already loaded (from another location?); unload it first. Nothing changed"
  ld=0; is_disabled "$old" && ld=1
  nd=0; is_disabled "$new" && nd=1
  LIST="$LIST $n:$loaded:$ld:$nd"
done

if [ -z "$LIST" ]; then
  log "no legacy $OLD.* jobs found; nothing to do"
  exit 0
fi

# --- 3. render and lint every replacement before touching anything ------------------
command -v plutil >/dev/null 2>&1 || die "plutil not found (macOS only)"
TMP=$(mktemp -d "${TMPDIR:-/tmp}/migrate-launchd.XXXXXX") || die "mktemp failed"

for item in $LIST; do
  n=${item%%:*}
  # ENVIRON (not -v) keeps backslashes literal; & < > are XML-escaped, never sed/awk-special.
  PLUGIN_VALUE=$LINK awk '
    function esc(s) { gsub(/&/, "\\&amp;", s); gsub(/</, "\\&lt;", s); gsub(/>/, "\\&gt;", s); return s }
    BEGIN { v = esc(ENVIRON["PLUGIN_VALUE"]); tok = "{{PLUGIN_ROOT}}" }
    { line = $0; out = ""
      while ((i = index(line, tok)) > 0) { out = out substr(line, 1, i - 1) v; line = substr(line, i + length(tok)) }
      print out line }' "$ROOT/launchd/$NEW.$n.plist" > "$TMP/$NEW.$n.plist" ||
    die "render of $NEW.$n.plist failed; nothing changed"
  plutil -lint "$TMP/$NEW.$n.plist" >/dev/null ||
    die "rendered $NEW.$n.plist failed plutil -lint (path with '--' or odd characters?); nothing changed"
done

# --- 4. back up legacy plists with digests, write the journal, repoint the link ------
mkdir -p "$BAK" && chmod 700 "$BAK" || die "cannot create $BAK"
SHAS=
for item in $LIST; do
  n=${item%%:*}
  _t=$(mktemp "$BAK/$OLD.$n.plist.XXXXXX") || die "cannot create a backup file in $BAK"
  cp -p "$LA/$OLD.$n.plist" "$_t" && cmp -s "$LA/$OLD.$n.plist" "$_t" && mv -f "$_t" "$BAK/$OLD.$n.plist" ||
    { rm -f "$_t"; die "backup of $OLD.$n.plist failed; nothing changed"; }
  SHAS="$SHAS $n=$(digest "$BAK/$OLD.$n.plist")"
done
sha_of() { for kv in $SHAS; do [ "${kv%%=*}" = "$1" ] && { printf '%s' "${kv#*=}"; return; }; done; }

had=0; prev=-
if [ -L "$LINK" ]; then had=1; prev=$(readlink "$LINK"); fi
_t=$(mktemp "$BAK/manifest.XXXXXX") || die "cannot write manifest"
{
  printf 'M\t%s\n' "$LA"
  printf 'L\t%s\t%s\t%s\n' "$LINK" "$had" "$prev"
  for item in $LIST; do
    IFS=: read -r n ll ld nd <<EOF
$item
EOF
    printf 'J\t%s\tpending\t%s\t%s\t%s\t%s\n' "$n" "$ll" "$ld" "$nd" "$(sha_of "$n")"
  done
} > "$_t" && mv -f "$_t" "$manifest" || die "cannot write manifest"
mkdir -p "$(dirname "$LINK")" && ln -sfn "$ROOT" "$LINK" || die "cannot point $LINK at $ROOT"

# --- 5. cut over one label at a time; verify, and restore the legacy job on failure --
DONE=
for item in $LIST; do
  IFS=: read -r n ll ld nd <<EOF
$item
EOF
  old=$OLD.$n; new=$NEW.$n; sha=$(sha_of "$n")
  ok=1
  journal "$n" cutover || ok=0
  if [ "$ok" = 1 ] && [ "$ll" = 1 ]; then
    launchctl bootout "$TARGET/$old" >/dev/null 2>&1
    if is_loaded "$old"; then err "$old is still loaded after bootout; leaving its plist alone"; ok=0; fi
  fi
  if [ "$ok" = 1 ]; then rm -f "$LA/$old.plist" || ok=0; fi
  [ "$ok" = 0 ] || safe_install "$TMP/$new.plist" "$LA/$new.plist" || ok=0
  if [ "$ok" = 1 ]; then
    if [ "$ld" = 1 ]; then
      launchctl disable "$TARGET/$new" || ok=0
    elif [ "$ll" = 1 ]; then
      launchctl enable "$TARGET/$new" >/dev/null 2>&1
      launchctl bootstrap "$TARGET" "$LA/$new.plist" && is_loaded "$new" || ok=0
    fi
  fi
  if [ "$ok" = 0 ]; then
    err "cutover of $n failed; restoring the legacy job"
    if ! rollback_label "$n" "$ll" "$ld" "$nd" "$sha"; then
      err "RECOVERY FAILED for $n; manifest kept at $manifest. Fix the cause, then run --rollback"
      exit 3
    fi
    if [ -z "$DONE" ]; then
      restore_link || exit 3
      mv -f "$manifest" "$manifest.failed" 2>/dev/null # nothing migrated and verified restored
    else
      err "already migrated:$DONE (undo with --rollback)"
    fi
    exit 1
  fi
  journal "$n" done || { err "cannot journal $n; manifest may be stale, run --rollback"; exit 3; }
  DONE="$DONE $n"
  log "migrated $n (loaded=$ll disabled=$ld)"
done

log "done:$DONE"
log "legacy plists kept in $BAK; undo with: $0 --rollback"
