#!/usr/bin/env bash
# Replace legacy com.reflect.* launchd jobs with the canonical com.plugly-memory.*
# jobs, transactionally, or undo that with --rollback. macOS only at runtime.
#
#   migrate-launchd.sh [--plugin-root DIR] [--plugin-link PATH]
#   migrate-launchd.sh --rollback
#
# Safety contract:
#   * A kernel flock, keyed to the launchd user domain (not to any directory option),
#     is held for the whole run, migrate or rollback. It dies with the process.
#   * Nothing is touched until the plugin dir is validated, the disabled-state query
#     succeeded, the state of every involved label is known (loaded or absent, never
#     "query failed"), every legacy job has a restorable regular-file plist, no
#     canonical label is loaded, the backup dir is distinct from LaunchAgents, and
#     every replacement plist is rendered and linted.
#   * Only labels that exist (plist in LaunchAgents, or loaded) are replaced.
#   * Per label, the legacy job's loaded state and launchd override (unset, disabled
#     or enabled) are snapshotted. A disabled legacy job stays disabled and its
#     replacement is installed disabled. A job that was not loaded is not started.
#     Overrides are only written when needed and restored to their snapshot.
#   * Legacy plists are backed up with a SHA-256 digest. A job is confirmed absent
#     from launchd (not merely "print failed") immediately before its plist is moved.
#   * The manifest is versioned and strictly validated before rollback acts on it.
#     Progress is journaled per label (pending, cutover, done, restored). If a cutover
#     fails, that label is restored and verified; if recovery fails the manifest is
#     kept and the exit status is 3. --rollback skips labels that were never cut over
#     or are already restored, moves the canonical plists out, restores legacy plists
#     (digest-checked), overrides, loaded state and the previous plugin link.
#   * Backups and the journal are flushed with sync(8) before a live plist is removed
#     (best effort: macOS sync does not force a full device flush).
#
# Test hooks (also usable on odd layouts): --launch-agents DIR, --backup-dir DIR,
# --uid N. Requires bash 3.2+, awk, cmp, mktemp, perl (for flock), launchctl, plutil
# and shasum or sha256sum on PATH. Exit: 0 ok, 1 refused or failed (state verified),
# 2 usage, 3 recovery failed or manifest unusable (manifest kept; fix, run --rollback).
set -u

NAMES="drain forget idle maintenance synthesis"
OLD=com.reflect
NEW=com.plugly-memory
TAB=$(printf '\t')
MANIFEST_VERSION=2

ROOT_ARG=
LINK=$HOME/.plugly-memory/plugin-root
LA=$HOME/Library/LaunchAgents
BAK=$HOME/.plugly-memory/launchd-legacy
UID_N=
ROLLBACK=0

die() { printf 'migrate-launchd: %s\n' "$*" >&2; exit 1; }
err() { printf 'migrate-launchd: %s\n' "$*" >&2; }
log() { printf '%s\n' "$*"; }

ARGS=("$@")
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

# Absolute paths only, and no control characters (tab, newline, ...): relative or
# option-like values must never reach file commands, and manifest fields must not shift.
abspath() { case $1 in /*) printf '%s' "$1" ;; *) printf '%s/%s' "$PWD" "$1" ;; esac; }
for v in LINK LA BAK; do
  eval "cur=\$$v"
  case $cur in *[[:cntrl:]]*) die "$v path contains a control character (tab or newline)" ;; esac
  eval "$v=\$(abspath \"\$cur\")"
done
if [ -n "$ROOT_ARG" ]; then
  case $ROOT_ARG in *[[:cntrl:]]*) die "plugin root contains a control character" ;; esac
  ROOT_ARG=$(abspath "$ROOT_ARG")
fi

command -v launchctl >/dev/null 2>&1 || die "launchctl not found (macOS only)"
command -v mktemp >/dev/null 2>&1 || die "mktemp not found"
[ -n "$UID_N" ] || UID_N=$(id -u)
case $UID_N in ""|*[!0-9]*) die "--uid must be a number" ;; esac
TARGET=gui/$UID_N

# --- kernel lock, keyed to the user domain, then re-exec holding it -----------------
if [ -z "${MIGRATE_LAUNCHD_LOCKED:-}" ]; then
  command -v perl >/dev/null 2>&1 || die "perl not found (needed for flock)"
  LOCKFILE=$HOME/.plugly-memory/.migrate-launchd.$UID_N.lock
  mkdir -p "$(dirname "$LOCKFILE")" || die "cannot create $(dirname "$LOCKFILE")"
  [ ! -L "$LOCKFILE" ] || die "$LOCKFILE is a symlink"
  MIGRATE_LAUNCHD_LOCKED=1 exec perl -e '
    use Fcntl qw(:flock); $^F = 255;
    open(my $fh, ">>", shift) or do { print STDERR "migrate-launchd: cannot open the lock file\n"; exit 1 };
    flock($fh, LOCK_EX | LOCK_NB) or do { print STDERR "migrate-launchd: another run holds the lock\n"; exit 1 };
    exec @ARGV or exit 1' "$LOCKFILE" bash "$0" ${ARGS[@]+"${ARGS[@]}"}
fi

TMP=
cleanup() { [ -z "$TMP" ] || rm -rf "$TMP"; }
trap cleanup EXIT
trap 'exit 130' INT TERM

# Hash via stdin, propagate tool errors, require a real 64-digit hex digest.
digest() {
  if command -v shasum >/dev/null 2>&1; then _o=$(shasum -a 256 < "$1") || return 1
  elif command -v sha256sum >/dev/null 2>&1; then _o=$(sha256sum < "$1") || return 1
  else return 1; fi
  _o=${_o%% *}
  case $_o in ""|*[!0-9a-f]*) return 1 ;; esac
  [ ${#_o} = 64 ] || return 1
  printf '%s' "$_o"
}
digest /dev/null >/dev/null || die "cannot compute SHA-256 (need a working shasum or sha256sum)"

# loaded | absent | unknown. A failed query must never read as "not loaded".
launch_state() {
  _out=$(launchctl print "$TARGET/$1" 2>&1); _rc=$?
  if [ "$_rc" = 0 ]; then echo loaded
  elif [ "$_rc" = 113 ]; then echo absent
  else case $_out in *"Could not find service"*) echo absent ;; *) echo unknown ;; esac; fi
}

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
    _d=$(digest "$_live") && [ "$_d" = "$2" ] || { err "$_live differs from the backed up bytes (or cannot be hashed); resolve by hand"; return 1; }
  else
    _d=$(digest "$_bak") && [ -f "$_bak" ] && [ ! -L "$_bak" ] && [ "$_d" = "$2" ] ||
      { err "backup $_bak is missing or does not match its digest"; return 1; }
  fi
}

# Put one label back to its snapshot. Verified at every step; returns 1 on any failure.
rollback_label() { # name lloaded ldis ndis sha
  _n=$1; _ll=$2; _ld=$3; _nd=$4; _sha=$5
  _old=$OLD.$_n; _new=$NEW.$_n
  verify_legacy "$_n" "$_sha" || return 1
  _st=$(launch_state "$_new")
  if [ "$_st" = loaded ]; then launchctl bootout "$TARGET/$_new" >/dev/null 2>&1; _st=$(launch_state "$_new"); fi
  [ "$_st" = absent ] || { err "$_new is not confirmed unloaded (state: $_st)"; return 1; }
  if [ -e "$LA/$_new.plist" ] || [ -L "$LA/$_new.plist" ]; then
    mkdir -p "$BAK/canonical" && check_bak_dir || return 1
    _d=$(mktemp "$BAK/canonical/$_new.plist.XXXXXX") || return 1
    mv -f "$LA/$_new.plist" "$_d" || { err "cannot move $_new.plist out of $LA"; return 1; }
  fi
  if [ ! -e "$LA/$_old.plist" ]; then
    safe_install "$BAK/$_old.plist" "$LA/$_old.plist" || { err "cannot restore $_old.plist"; return 1; }
  fi
  # Overrides: restore the canonical label's snapshot; never write the legacy one
  # unless a disabled-but-loaded job needs a temporary enable to be bootstrapped.
  case $_nd in
    1) launchctl disable "$TARGET/$_new" >/dev/null 2>&1 || { err "cannot restore the override of $_new"; return 1; } ;;
    2) launchctl enable "$TARGET/$_new" >/dev/null 2>&1 || { err "cannot restore the override of $_new"; return 1; } ;;
  esac
  if [ "$_ll" = 1 ]; then
    _st=$(launch_state "$_old")
    case $_st in
      loaded) : ;;
      absent)
        [ "$_ld" != 1 ] || launchctl enable "$TARGET/$_old" >/dev/null 2>&1 || { err "cannot enable $_old"; return 1; }
        launchctl bootstrap "$TARGET" "$LA/$_old.plist" || { err "$_old did not come back; run: launchctl bootstrap $TARGET $LA/$_old.plist"; return 1; }
        [ "$_ld" != 1 ] || launchctl disable "$TARGET/$_old" >/dev/null 2>&1 || { err "cannot re-disable $_old"; return 1; }
        [ "$(launch_state "$_old")" = loaded ] || { err "$_old is not loaded after bootstrap"; return 1; } ;;
      *) err "state of $_old is unknown; cannot restore it"; return 1 ;;
    esac
  fi
  return 0
}

restore_link() { # reads the L line of the manifest; only undoes what this run did
  while IFS=$TAB read -r tag lpath had prev root; do
    [ "$tag" = L ] || continue
    [ -L "$lpath" ] || { [ "$had" = 1 ] && ln -sfn "$prev" "$lpath"; continue; }
    if [ "$(readlink "$lpath")" != "$root" ]; then
      err "$lpath no longer points at $root; leaving it alone"; continue
    fi
    if [ "$had" = 1 ]; then ln -sfn "$prev" "$lpath" || { err "cannot restore $lpath"; return 1; }
    else rm -f "$lpath" || { err "cannot remove $lpath"; return 1; }; fi
  done < "$manifest"
}

# Reject a manifest that is not exactly what this script writes (any field shift,
# unknown tag, bad digest) before anything is acted on.
validate_manifest() {
  [ -f "$manifest" ] && [ ! -L "$manifest" ] && [ -O "$manifest" ] || { err "$manifest is not a regular file you own"; return 1; }
  case $(head -c 2 "$manifest") in
    "V$TAB") : ;;
    *) err "$manifest is in an older format (written by an earlier version of this script). It was left untouched; roll back with that version, or by hand from $BAK"; return 1 ;;
  esac
  awk -F'\t' -v ver="$MANIFEST_VERSION" '
    function bad(m) { print "line " NR ": " m > "/dev/stderr"; fail = 1 }
    function clean(s) { return s !~ /[[:cntrl:]]/ }
    NR == 1 { if ($1 != "V" || NF != 2 || $2 != ver) bad("bad version line") ; next }
    $1 == "M" { m++; if (NF != 2 || $2 !~ /^\// || !clean($2)) bad("bad M line"); next }
    $1 == "U" { u++; if (NF != 2 || $2 !~ /^[0-9]+$/) bad("bad U line"); next }
    $1 == "L" { l++; if (NF != 5 || $2 !~ /^\// || ($3 != 0 && $3 != 1) || $4 == "" || $5 !~ /^\// || !clean($2 $4 $5)) bad("bad L line"); next }
    $1 == "J" { j++
      if (NF != 7 || $2 !~ /^(drain|forget|idle|maintenance|synthesis)$/ || seen[$2]++) bad("bad J line")
      else if ($3 !~ /^(pending|cutover|done|restored)$/ || $4 !~ /^[01]$/ || $5 !~ /^[012]$/ || $6 !~ /^[012]$/ ||
               length($7) != 64 || $7 !~ /^[0-9a-f]+$/) bad("bad J fields")
      next }
    { bad("unknown record") }
    END { if (m != 1 || u != 1 || l != 1 || j < 1) bad("missing or duplicate records"); exit fail }
  ' "$manifest" || { err "$manifest failed validation; left untouched"; return 1; }
}

check_bak_dir() { # backup dir and its canonical/ subdir must be real, owned, non-symlink dirs
  [ -d "$BAK" ] && [ ! -L "$BAK" ] && [ -O "$BAK" ] || { err "$BAK must be a real directory you own"; return 1; }
  if [ -e "$BAK/canonical" ] || [ -L "$BAK/canonical" ]; then
    [ -d "$BAK/canonical" ] && [ ! -L "$BAK/canonical" ] && [ -O "$BAK/canonical" ] ||
      { err "$BAK/canonical must be a real directory you own"; return 1; }
  fi
}

if [ "$ROLLBACK" = 1 ]; then
  check_bak_dir || exit 3
  [ -f "$manifest" ] || die "no manifest at $manifest, nothing to roll back"
  validate_manifest || exit 3
  while IFS=$TAB read -r tag a b _; do
    [ "$tag" = M ] && [ "$a" != "$LA" ] && die "manifest was written for $a, not $LA; nothing changed"
    [ "$tag" = U ] && [ "$a" != "$UID_N" ] && die "manifest was written for uid $a, not $UID_N; nothing changed"
  done < "$manifest"
  while IFS=$TAB read -r tag n prog ll ld nd sha; do
    case $tag$prog in Jcutover|Jdone) verify_legacy "$n" "$sha" || exit 1 ;; esac
  done < "$manifest"
  mkdir -p "$BAK/canonical" && check_bak_dir || exit 3
  fail=0
  while IFS=$TAB read -r tag n prog ll ld nd sha; do
    [ "$tag" = J ] || continue
    case $prog in
      pending) log "left $OLD.$n alone (never cut over)"; continue ;;
      restored) log "$OLD.$n already restored"; continue ;;
    esac
    if rollback_label "$n" "$ll" "$ld" "$nd" "$sha" && journal "$n" restored; then log "restored $OLD.$n"; else fail=1; fi
  done < "$manifest"
  [ "$fail" = 0 ] || { err "rollback incomplete; manifest kept at $manifest, fix and rerun --rollback"; exit 3; }
  restore_link || exit 3
  mv -f "$manifest" "$manifest.rolled-back" || { err "cannot retire manifest"; exit 3; }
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
[ -d "$LA" ] || die "$LA is not a directory"
[ ! -f "$manifest" ] || die "a previous migration manifest exists ($manifest); run --rollback first, or move it away if rolled back by hand"
if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
  die "$LINK exists and is not a symlink; move it away"
fi
if [ -e "$BAK" ] || [ -L "$BAK" ]; then check_bak_dir || exit 1; fi
# The backup dir must not be, contain, or sit inside LaunchAgents, aliases included:
# otherwise the "backup" replaces the source and cutover deletes the only copy.
LA_REAL=$(cd "$LA" && pwd -P)
if [ -d "$BAK" ]; then BAK_REAL=$(cd "$BAK" && pwd -P)
elif [ -d "$(dirname "$BAK")" ]; then BAK_REAL=$(cd "$(dirname "$BAK")" && pwd -P)/$(basename "$BAK")
else BAK_REAL=$BAK; fi
case $BAK_REAL/ in "$LA_REAL"/*) die "backup dir $BAK is LaunchAgents or inside it" ;; esac
case $LA_REAL/ in "$BAK_REAL"/*) die "LaunchAgents is the backup dir or inside it" ;; esac

# A failed query must abort: an empty snapshot would let a disabled job get an enabled twin.
DISABLED_OUT=$(launchctl print-disabled "$TARGET" 2>/dev/null) ||
  die "launchctl print-disabled $TARGET failed; cannot read disabled state, nothing changed"
override_of() { # 0 unset, 1 disabled, 2 enabled; literal label, tolerant of spacing
  _v=$(printf '%s\n' "$DISABLED_OUT" | awk -v l="\"$1\"" '
    { i = index($0, l); if (i == 0) next
      rest = substr($0, i + length(l))
      if (rest ~ /^[ \t]*=>/) { sub(/^[ \t]*=>[ \t]*/, "", rest); gsub(/[ \t;,]+$/, "", rest); print rest; exit } }')
  case $_v in disabled|true) echo 1 ;; enabled|false) echo 2 ;; *) echo 0 ;; esac
}

LIST=
for n in $NAMES; do
  old=$OLD.$n; new=$NEW.$n
  have_plist=0; { [ -e "$LA/$old.plist" ] || [ -L "$LA/$old.plist" ]; } && have_plist=1
  ost=$(launch_state "$old")
  [ "$ost" != unknown ] || die "cannot tell whether $old is loaded (launchctl print failed); nothing changed"
  if [ "$have_plist" = 0 ] && [ "$ost" = absent ]; then continue; fi
  [ "$have_plist" = 1 ] ||
    die "$old is loaded but has no plist in $LA, so it cannot be restored; resolve it by hand"
  [ ! -L "$LA/$old.plist" ] && [ -f "$LA/$old.plist" ] ||
    die "$LA/$old.plist is not a regular file; resolve it by hand"
  { [ ! -e "$LA/$new.plist" ] && [ ! -L "$LA/$new.plist" ]; } ||
    die "$LA/$new.plist already exists; run --rollback or move it away"
  nst=$(launch_state "$new")
  [ "$nst" = absent ] ||
    die "$new is loaded or its state is unknown (from another location?); unload it first. Nothing changed"
  loaded=0; [ "$ost" = loaded ] && loaded=1
  LIST="$LIST $n:$loaded:$(override_of "$old"):$(override_of "$new")"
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
mkdir -p "$BAK" && chmod 700 "$BAK" && check_bak_dir || die "cannot create a private $BAK"
SHAS=
for item in $LIST; do
  n=${item%%:*}
  _t=$(mktemp "$BAK/$OLD.$n.plist.XXXXXX") || die "cannot create a backup file in $BAK"
  cp -p "$LA/$OLD.$n.plist" "$_t" && cmp -s "$LA/$OLD.$n.plist" "$_t" && mv -f "$_t" "$BAK/$OLD.$n.plist" ||
    { rm -f "$_t"; die "backup of $OLD.$n.plist failed; nothing changed"; }
  _d=$(digest "$BAK/$OLD.$n.plist") || die "cannot hash the backup of $OLD.$n.plist; nothing changed"
  SHAS="$SHAS $n=$_d"
done
sha_of() { for kv in $SHAS; do [ "${kv%%=*}" = "$1" ] && { printf '%s' "${kv#*=}"; return; }; done; }

had=0; prev=-
if [ -L "$LINK" ]; then had=1; prev=$(readlink "$LINK"); fi
_t=$(mktemp "$BAK/manifest.XXXXXX") || die "cannot write manifest"
{
  printf 'V\t%s\n' "$MANIFEST_VERSION"
  printf 'M\t%s\n' "$LA"
  printf 'U\t%s\n' "$UID_N"
  printf 'L\t%s\t%s\t%s\t%s\n' "$LINK" "$had" "$prev" "$ROOT"
  for item in $LIST; do
    IFS=: read -r n ll ld nd <<EOF
$item
EOF
    printf 'J\t%s\tpending\t%s\t%s\t%s\t%s\n' "$n" "$ll" "$ld" "$nd" "$(sha_of "$n")"
  done
} > "$_t" && mv -f "$_t" "$manifest" || die "cannot write manifest"
validate_manifest || die "internal error: the manifest just written does not validate"
mkdir -p "$(dirname "$LINK")" && ln -sfn "$ROOT" "$LINK" || die "cannot point $LINK at $ROOT"
sync

# --- 5. cut over one label at a time; verify, and restore the legacy job on failure --
DONE=
for item in $LIST; do
  IFS=: read -r n ll ld nd <<EOF
$item
EOF
  old=$OLD.$n; new=$NEW.$n; sha=$(sha_of "$n")
  ok=1
  journal "$n" cutover || ok=0
  [ "$ok" = 0 ] || sync
  if [ "$ok" = 1 ]; then
    # Verified absence right before the plist moves, whatever the state at preflight.
    st=$(launch_state "$old")
    if [ "$st" = loaded ]; then launchctl bootout "$TARGET/$old" >/dev/null 2>&1; st=$(launch_state "$old"); fi
    [ "$st" = absent ] || { err "$old is not confirmed unloaded (state: $st); leaving its plist alone"; ok=0; }
  fi
  if [ "$ok" = 1 ]; then rm -f "$LA/$old.plist" || ok=0; fi
  [ "$ok" = 0 ] || safe_install "$TMP/$new.plist" "$LA/$new.plist" || ok=0
  if [ "$ok" = 1 ]; then
    if [ "$ld" = 1 ]; then
      launchctl disable "$TARGET/$new" || ok=0           # legacy was disabled: so is the replacement
    elif [ "$nd" = 1 ]; then
      launchctl enable "$TARGET/$new" >/dev/null 2>&1 || ok=0   # mirror an enabled legacy job
    fi
    if [ "$ok" = 1 ] && [ "$ld" != 1 ] && [ "$ll" = 1 ]; then
      launchctl bootstrap "$TARGET" "$LA/$new.plist" && [ "$(launch_state "$new")" = loaded ] || ok=0
    fi
  fi
  if [ "$ok" = 0 ]; then
    err "cutover of $n failed; restoring the legacy job"
    if ! rollback_label "$n" "$ll" "$ld" "$nd" "$sha" || ! journal "$n" restored; then
      err "RECOVERY FAILED for $n; manifest kept at $manifest. Fix the cause, then run --rollback"
      exit 3
    fi
    if [ -z "$DONE" ]; then
      restore_link || exit 3
      mv -f "$manifest" "$manifest.failed" || { err "cannot retire $manifest; run --rollback"; exit 3; }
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
