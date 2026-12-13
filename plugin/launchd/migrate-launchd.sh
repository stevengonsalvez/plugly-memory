#!/usr/bin/env bash
# Replace legacy com.reflect.* launchd jobs with the canonical com.plugly-memory.*
# jobs, transactionally, or undo that with --rollback. macOS only at runtime.
#
#   migrate-launchd.sh [--plugin-root DIR] [--plugin-link PATH]
#   migrate-launchd.sh --rollback
#
# Safety contract:
#   * Nothing is touched until the plugin dir is validated, every legacy job has a
#     restorable plist, and every replacement plist is rendered and `plutil -lint`ed.
#   * Only labels that exist (plist in LaunchAgents, or loaded) are replaced.
#   * A disabled legacy job stays disabled; its replacement is installed disabled.
#   * Legacy plists are backed up (and verified) before any cutover. If bootstrap of a
#     replacement fails, that legacy job is restored and the run stops.
#   * --rollback moves the canonical plists out of LaunchAgents and restores the
#     legacy ones, from the manifest written at cutover.
#
# Test hooks (also usable on odd layouts): --launch-agents DIR, --backup-dir DIR,
# --uid N. Requires bash 3.2+, awk, cmp, launchctl and plutil on PATH.
set -u

NAMES="drain forget idle maintenance synthesis"
OLD=com.reflect
NEW=com.plugly-memory

ROOT_ARG=
LINK=$HOME/.plugly-memory/plugin-root
LA=$HOME/Library/LaunchAgents
BAK=$HOME/.plugly-memory/launchd-legacy
UID_N=
ROLLBACK=0

die() { printf 'migrate-launchd: %s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*"; }

while [ $# -gt 0 ]; do
  case $1 in
    --plugin-root) [ $# -ge 2 ] || die "--plugin-root needs a value"; ROOT_ARG=$2; shift 2 ;;
    --plugin-link) [ $# -ge 2 ] || die "--plugin-link needs a value"; LINK=$2; shift 2 ;;
    --launch-agents) [ $# -ge 2 ] || die "--launch-agents needs a value"; LA=$2; shift 2 ;;
    --backup-dir) [ $# -ge 2 ] || die "--backup-dir needs a value"; BAK=$2; shift 2 ;;
    --uid) [ $# -ge 2 ] || die "--uid needs a value"; UID_N=$2; shift 2 ;;
    --rollback) ROLLBACK=1; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) printf 'migrate-launchd: unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

command -v launchctl >/dev/null 2>&1 || die "launchctl not found (macOS only)"
[ -n "$UID_N" ] || UID_N=$(id -u)
TARGET=gui/$UID_N

is_loaded() { launchctl print "$TARGET/$1" >/dev/null 2>&1; }

# `launchctl print-disabled` prints `"label" => disabled` (or `=> true` on older macOS).
DISABLED_OUT=$(launchctl print-disabled "$TARGET" 2>/dev/null || true)
is_disabled() {
  printf '%s\n' "$DISABLED_OUT" |
    grep -Eq "\"$1\"[[:space:]]*=>[[:space:]]*(disabled|true)"
}

# Copy to a temp name in the destination dir, then rename, so a reader never sees half a file.
install_file() { # src dst
  cp -p "$1" "$2.tmp.$$" && mv -f "$2.tmp.$$" "$2"
}

manifest=$BAK/manifest

if [ "$ROLLBACK" = 1 ]; then
  [ -f "$manifest" ] || die "no manifest at $manifest, nothing to roll back"
  # Verify every backup first so a missing file cannot leave a half rollback.
  while read -r name state; do
    [ -n "$name" ] || continue
    [ -f "$LA/$OLD.$name.plist" ] || [ -f "$BAK/$OLD.$name.plist" ] ||
      die "no restorable plist for $OLD.$name in $LA or $BAK"
  done < "$manifest"
  fail=0
  while read -r name state; do
    [ -n "$name" ] || continue
    launchctl bootout "$TARGET/$NEW.$name" >/dev/null 2>&1
    if [ -f "$LA/$NEW.$name.plist" ]; then
      mkdir -p "$BAK/canonical" && mv -f "$LA/$NEW.$name.plist" "$BAK/canonical/" ||
        die "cannot move $NEW.$name.plist out of $LA"
    fi
    if [ ! -f "$LA/$OLD.$name.plist" ]; then
      install_file "$BAK/$OLD.$name.plist" "$LA/$OLD.$name.plist" ||
        die "cannot restore $OLD.$name.plist"
    fi
    if [ "$state" = active ]; then
      launchctl enable "$TARGET/$OLD.$name" >/dev/null 2>&1
      if ! is_loaded "$OLD.$name"; then
        launchctl bootstrap "$TARGET" "$LA/$OLD.$name.plist" || {
          printf 'migrate-launchd: bootstrap of %s failed\n' "$OLD.$name" >&2; fail=1; }
      fi
    else
      launchctl disable "$TARGET/$OLD.$name" >/dev/null 2>&1
    fi
    log "restored $OLD.$name ($state)"
  done < "$manifest"
  [ "$fail" = 0 ] || die "rollback incomplete; manifest kept at $manifest, fix and rerun --rollback"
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
case $LINK in *"
"*) die "plugin link path contains a newline" ;; esac

# --- 2. discover legacy jobs, preflight --------------------------------------------
[ -f "$manifest" ] && die "a previous migration manifest exists ($manifest); run --rollback first, or remove it if rolled back by hand"
if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
  die "$LINK exists and is not a symlink; move it away"
fi

LIST=
for n in $NAMES; do
  old=$OLD.$n
  have_plist=0; [ -f "$LA/$old.plist" ] && have_plist=1
  if [ "$have_plist" = 0 ] && ! is_loaded "$old"; then continue; fi
  [ "$have_plist" = 1 ] ||
    die "$old is loaded but has no plist in $LA, so it cannot be restored; resolve it by hand"
  [ ! -e "$LA/$NEW.$n.plist" ] ||
    die "$LA/$NEW.$n.plist already exists; run --rollback or move it away"
  if is_disabled "$old"; then state=disabled; else state=active; fi
  LIST="$LIST $n:$state"
done

if [ -z "$LIST" ]; then
  log "no legacy $OLD.* jobs found; nothing to do"
  exit 0
fi

# --- 3. render and lint every replacement before touching anything ------------------
command -v plutil >/dev/null 2>&1 || die "plutil not found (macOS only)"
TMP=$(mktemp -d "${TMPDIR:-/tmp}/migrate-launchd.XXXXXX") || die "mktemp failed"
trap 'rm -rf "$TMP"' EXIT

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

# --- 4. back up legacy plists, verify, write manifest, repoint the stable link ------
mkdir -p "$BAK" || die "cannot create $BAK"
for item in $LIST; do
  n=${item%%:*}
  cp -p "$LA/$OLD.$n.plist" "$BAK/$OLD.$n.plist" && cmp -s "$LA/$OLD.$n.plist" "$BAK/$OLD.$n.plist" ||
    die "backup of $OLD.$n.plist failed; nothing changed"
done
for item in $LIST; do printf '%s %s\n' "${item%%:*}" "${item#*:}"; done > "$manifest.tmp.$$" &&
  mv -f "$manifest.tmp.$$" "$manifest" || die "cannot write manifest"
mkdir -p "$(dirname "$LINK")" && ln -sfn "$ROOT" "$LINK" || die "cannot point $LINK at $ROOT"

# --- 5. cut over one label at a time; restore the legacy job on failure -------------
restore_one() { # name state
  launchctl bootout "$TARGET/$NEW.$1" >/dev/null 2>&1
  rm -f "$LA/$NEW.$1.plist"
  install_file "$BAK/$OLD.$1.plist" "$LA/$OLD.$1.plist"
  if [ "$2" = active ]; then
    launchctl enable "$TARGET/$OLD.$1" >/dev/null 2>&1
    is_loaded "$OLD.$1" || launchctl bootstrap "$TARGET" "$LA/$OLD.$1.plist" ||
      printf 'migrate-launchd: could not rebootstrap %s; run: launchctl bootstrap %s %s\n' \
        "$OLD.$1" "$TARGET" "$LA/$OLD.$1.plist" >&2
  fi
}

DONE=
for item in $LIST; do
  n=${item%%:*}; state=${item#*:}
  launchctl bootout "$TARGET/$OLD.$n" >/dev/null 2>&1
  rm -f "$LA/$OLD.$n.plist"
  ok=1
  install_file "$TMP/$NEW.$n.plist" "$LA/$NEW.$n.plist" || ok=0
  if [ "$ok" = 1 ]; then
    if [ "$state" = disabled ]; then
      launchctl disable "$TARGET/$NEW.$n" || ok=0
    else
      launchctl enable "$TARGET/$NEW.$n" >/dev/null 2>&1
      launchctl bootstrap "$TARGET" "$LA/$NEW.$n.plist" || ok=0
    fi
  fi
  if [ "$ok" = 0 ]; then
    restore_one "$n" "$state"
    printf 'migrate-launchd: cutover of %s failed; legacy job restored.\n' "$n" >&2
    if [ -z "$DONE" ]; then
      rm -f "$manifest" # nothing migrated: leave no manifest to block a retry
    else
      printf 'migrate-launchd: already migrated:%s (undo with --rollback)\n' "$DONE" >&2
    fi
    exit 1
  fi
  DONE="$DONE $n($state)"
  log "migrated $n ($state)"
done

log "done:$DONE"
log "legacy plists kept in $BAK; undo with: $0 --rollback"
