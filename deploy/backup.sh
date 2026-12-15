#!/bin/sh
# Backups into /backups (deploy/backups on the host): a dump of the citata database, a tar of the object store (the
# original files the versions name by hash) and a tar of the ingestion ledger's files (its records are in the dump),
# plus a dump of each database named in BACKUP_EXTRA_DATABASES on the same server (a sign-in provider's, say).
# The newest BACKUP_KEEP of each are kept; older ones are removed only after a run that fully succeeded.
#   (no argument)  every night at BACKUP_AT (in TZ), as compose's backup service
#   now            one backup at once: docker compose run --rm backup now
#   restore-test   restore the newest backup into a scratch database and check it: every version's file is in the
#                  restored store with its hash, and the counts match the live database (docker compose run --rm
#                  backup restore-test). Exits 1 on any difference.
# A backup on the host's own disk is lost with the host: copy /backups elsewhere (README.md).
set -eu
umask 077  # the dumps hold the access log (who read what): only root on the host reads them
KEEP="${BACKUP_KEEP:-14}"
AT="${BACKUP_AT:-03:00}"
case "$KEEP" in '' | *[!0-9]* | 0) echo "BACKUP_KEEP must be a whole number of 1 or more" >&2; exit 2 ;; esac
date -d "$AT" +%s >/dev/null 2>&1 || { echo "BACKUP_AT must be a time of day such as 03:00, not $AT" >&2; exit 2; }
# one run at a time (the nightly one and a `now` before an update): a second waits for the first
exec 9>/backups/.lock
EXTRA="${BACKUP_EXTRA_DATABASES:-}"
for x in $EXTRA; do
  case "$x" in
    citata | objects | ledger | *[!a-z0-9_]*) echo "BACKUP_EXTRA_DATABASES: $x is not a database name it can take" >&2; exit 2 ;;
  esac
done
PARTS="citata objects ledger $EXTRA"
stamp=

dump() {
  flock 9
  rm -f /backups/.citata-* /backups/.objects-* /backups/.ledger-*  # left by a run that was killed (we hold the lock)
  for x in $EXTRA; do rm -f "/backups/.$x-"*; done
  stamp=$(date +%Y-%m-%dT%H%M%S)
  # each to a hidden temporary name first; renamed only once every part has succeeded
  pg_dump -h db -U citata -Fc -f "/backups/.citata-$stamp.dump" citata || return 1
  for x in $EXTRA; do
    pg_dump -h db -U citata -Fc -f "/backups/.$x-$stamp.dump" "$x" || return 1
  done
  # a load writing to the store meanwhile: its temporary files are left out, and tar's status 1 (a file changed or
  # vanished as it was read) is accepted, since the store's files are written once and never change
  rc=0
  tar -C /objects --exclude='*.tmp' -cf "/backups/.objects-$stamp.tar" . || rc=$?
  [ "$rc" -le 1 ] || return 1
  rc=0
  tar -C /ledger -cf "/backups/.ledger-$stamp.tar" . || rc=$?
  [ "$rc" -le 1 ] || return 1
  for f in "citata-$stamp.dump" "objects-$stamp.tar" "ledger-$stamp.tar" $(for x in $EXTRA; do echo "$x-$stamp.dump"; done); do
    mv "/backups/.$f" "/backups/$f" || return 1
  done
  for kind in $PARTS; do
    ls -1t /backups/"$kind"-* 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do rm -f "$old"; done
  done
  echo "backup $stamp done"
  stamp=
  flock -u 9
}

failed() {
  rm -f /backups/.citata-* /backups/.objects-* /backups/.ledger-*
  for x in $EXTRA; do rm -f "/backups/.$x-"*; done
  # a part already renamed into place is no backup without the others
  [ -z "$stamp" ] || rm -f "/backups/citata-$stamp.dump" "/backups/objects-$stamp.tar" "/backups/ledger-$stamp.tar"
  [ -z "$stamp" ] || for x in $EXTRA; do rm -f "/backups/$x-$stamp.dump"; done
  stamp=
  echo "backup FAILED; nothing older removed" >&2
  flock -u 9
}

restore_test() {
  flock 9  # not while a backup is being written
  dump=$(ls -1t /backups/citata-*.dump 2>/dev/null | head -n 1)
  [ -n "$dump" ] || { echo "restore-test: no backup in /backups" >&2; return 1; }
  s=${dump#/backups/citata-}; s=${s%.dump}
  objects="/backups/objects-$s.tar"
  ledger="/backups/ledger-$s.tar"
  for f in "$objects" "$ledger"; do
    [ -f "$f" ] || { echo "restore-test: $f is missing" >&2; return 1; }
  done
  echo "restore-test: backup $s"
  scratch=citata_restore_test
  work=$(mktemp -d) || return 1
  trap 'rm -rf "$work"; dropdb -h db -U citata --if-exists --force "$scratch" >/dev/null 2>&1 || true' EXIT
  dropdb -h db -U citata --if-exists --force "$scratch" 2>/dev/null || return 1
  createdb -h db -U citata "$scratch" || return 1
  # ParadeDB's own schema exists already in a new database: that one error is expected
  pg_restore -h db -U citata -d "$scratch" --no-owner "$dump" 2>"$work/restore.log" || true
  if grep -v 'schema "paradedb" already exists\|errors ignored on restore\|while PROCESSING TOC\|Error from TOC entry\|Command was: CREATE SCHEMA paradedb' \
      "$work/restore.log" | grep -q .; then
    cat "$work/restore.log" >&2
    echo "restore-test FAILED: pg_restore reported errors" >&2
    return 1
  fi
  mkdir "$work/objects" "$work/ledger" || return 1
  tar -C "$work/objects" -xf "$objects" || { echo "restore-test FAILED: $objects does not unpack" >&2; return 1; }
  tar -C "$work/ledger" -xf "$ledger" || { echo "restore-test FAILED: $ledger does not unpack" >&2; return 1; }
  q() { psql -h db -U citata -d "$1" -AtX -v ON_ERROR_STOP=1 -c "$2"; }
  bad=0
  count=0
  hashes=$(q "$scratch" "SELECT DISTINCT source_hash FROM kb.version WHERE source_hash IS NOT NULL") || return 1
  for h in $hashes; do
    count=$((count + 1))
    f="$work/objects/$(echo "$h" | cut -c1-2)/$(echo "$h" | cut -c3-)"
    if [ ! -f "$f" ]; then
      echo "  missing from the store: $h" >&2; bad=1
    elif [ "$(sha256sum "$f" | cut -d' ' -f1)" != "$h" ]; then
      echo "  damaged in the store: $h" >&2; bad=1
    fi
  done
  live_hashes=$(q citata "SELECT count(DISTINCT source_hash) FROM kb.version WHERE source_hash IS NOT NULL") || return 1
  [ "$count" -gt 0 ] || [ "$live_hashes" -eq 0 ] || { echo "  no original files in the backup" >&2; bad=1; }
  echo "  $count original files checked against their hashes"
  # the ingestion ledger: a file for every version it records (its full check is citata verify --ledger, after a
  # real restore)
  if [ "$(q "$scratch" "SELECT to_regclass('ledger.artifact_versions') IS NOT NULL")" = t ]; then
    recorded=$(q "$scratch" "SELECT count(*) FROM ledger.artifact_versions") || return 1
    files=$(find "$work/ledger" -type f | wc -l)
    echo "  ledger: $recorded versions recorded, $files files"
    [ "$files" -ge "$recorded" ] || { echo "  the ledger tar has fewer files than the ledger records" >&2; bad=1; }
  fi
  # the restored counts against the live database: equal, unless a load ran after the backup (then live has more)
  for t in kb.corpus kb.work kb.version kb.provision kb.relation kb.schema_upgrade; do
    restored=$(q "$scratch" "SELECT count(*) FROM $t") || return 1
    live=$(q citata "SELECT count(*) FROM $t") || return 1
    echo "  $t: $restored restored, $live live"
    [ "$restored" -le "$live" ] || { echo "  $t has more rows in the backup than live" >&2; bad=1; }
    [ "$restored" -gt 0 ] || [ "$live" -eq 0 ] || { echo "  $t is empty in the backup" >&2; bad=1; }
  done
  # the other databases' dumps: present and readable (restoring them is their own software's business)
  for x in $EXTRA; do
    if pg_restore -l "/backups/$x-$s.dump" >/dev/null 2>&1; then
      echo "  $x: dump readable"
    else
      echo "  $x: dump missing or unreadable" >&2; bad=1
    fi
  done
  [ "$bad" -eq 0 ] || { echo "restore-test FAILED" >&2; return 1; }
  echo "restore-test passed"
}

case "${1:-}" in
  now)
    trap '[ -z "$stamp" ] || failed; exit 143' TERM INT
    dump || { failed; exit 1; }
    exit 0 ;;
  restore-test)
    restore_test || exit 1
    exit 0 ;;
  "") ;;
  *) echo "usage: backup.sh [now | restore-test]" >&2; exit 2 ;;
esac
# docker stop: end soon, removing a run's partial files (the shell is PID 1 and would ignore the signal). A signal
# during pg_dump or tar is handled when it returns; if docker kills first, the next run removes what was left.
trap '[ -z "$stamp" ] || failed; exit 143' TERM INT
while :; do
  now=$(date +%s)
  next=$(date -d "$AT" +%s)
  [ "$next" -gt "$now" ] || next=$(date -d "tomorrow $AT" +%s)
  sleep $((next - now)) &
  wait $! || exit 143
  dump || failed
done
