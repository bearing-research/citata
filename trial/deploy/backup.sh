#!/bin/sh
# Nightly backups into /backups (a directory on the VM): a dump of each database, a tar of citata's object store
# (the original files the versions name by hash) and a tar of the ingestion ledger's files (the downloads,
# conversions and corrections it records; its records are in the citata dump). The newest BACKUP_KEEP of each are kept, older ones removed only
# after a run that fully succeeded. Run by compose's backup service; `docker compose run --rm backup now` makes one
# at once. The trial database holds the testers' judgements, which cannot be rebuilt. Copy /backups off the VM
# yourself (rsync, rclone, ...): a backup on the same disk is lost with the VM.
set -eu
KEEP="${BACKUP_KEEP:-14}"
AT="${BACKUP_AT:-03:00}"
case "$KEEP" in '' | *[!0-9]* | 0) echo "BACKUP_KEEP must be a whole number of 1 or more" >&2; exit 2 ;; esac
stamp=

dump() {
  rm -f /backups/.trial-* /backups/.citata-* /backups/.objects-* /backups/.ledger-*  # left by a run that was killed
  stamp=$(date +%Y-%m-%dT%H%M%S)
  # each to a hidden temporary name first; renamed only once every part has succeeded
  for db in trial citata; do
    pg_dump -h db -U citata -Fc -f "/backups/.$db-$stamp.dump" "$db" || return 1
  done
  # a load writing to the store meanwhile: its temporary files are left out, and tar's status 1 (a file changed or
  # vanished as it was read) is accepted, since the store's files are written once and never change
  rc=0
  tar -C /objects --exclude='*.tmp' -cf "/backups/.objects-$stamp.tar" . || rc=$?
  [ "$rc" -le 1 ] || return 1
  rc=0
  tar -C /ledger -cf "/backups/.ledger-$stamp.tar" . || rc=$?
  [ "$rc" -le 1 ] || return 1
  for f in "trial-$stamp.dump" "citata-$stamp.dump" "objects-$stamp.tar" "ledger-$stamp.tar"; do
    mv "/backups/.$f" "/backups/$f" || return 1
  done
  for kind in trial citata objects ledger; do
    ls -1t /backups/"$kind"-* 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do rm -f "$old"; done
  done
  echo "backup $stamp done"
  stamp=
}

failed() {
  rm -f /backups/.trial-* /backups/.citata-* /backups/.objects-* /backups/.ledger-*
  # a part already renamed into place is no backup without the others
  [ -z "$stamp" ] || rm -f "/backups/trial-$stamp.dump" "/backups/citata-$stamp.dump" "/backups/objects-$stamp.tar" \
    "/backups/ledger-$stamp.tar"
  stamp=
  echo "backup FAILED; nothing older removed" >&2
}
# docker stop: end soon, removing a run's partial files (the shell is PID 1 and would ignore the signal). A signal
# during pg_dump or tar is handled when it returns; if docker kills first, the next run removes what was left.
trap '[ -z "$stamp" ] || failed; exit 143' TERM INT

if [ "${1:-}" = now ]; then
  dump || { failed; exit 1; }
  exit 0
fi
while :; do
  now=$(date +%s)
  next=$(date -d "$AT" +%s)
  [ "$next" -gt "$now" ] || next=$(date -d "tomorrow $AT" +%s)
  sleep $((next - now)) &
  wait $! || exit 143
  dump || failed
done
