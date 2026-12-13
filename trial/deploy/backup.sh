#!/bin/sh
# Nightly backups into /backups (a directory on the VM): a dump of each database and a tar of citata's object store
# (the original files the versions name by hash). The newest BACKUP_KEEP of each are kept, older ones removed only
# after a run that fully succeeded. Run by compose's backup service; `docker compose run --rm backup now` makes one
# at once. The trial database holds the testers' judgements, which cannot be rebuilt. Copy /backups off the VM
# yourself (rsync, rclone, ...): a backup on the same disk is lost with the VM.
set -eu
KEEP="${BACKUP_KEEP:-14}"
AT="${BACKUP_AT:-03:00}"

dump() {
  stamp=$(date +%Y-%m-%dT%H%M%S)
  # each to a hidden temporary name first; renamed only once every part has succeeded
  for db in trial citata; do
    pg_dump -h db -U citata -Fc -f "/backups/.$db-$stamp.dump" "$db" || return 1
  done
  tar -C /objects -cf "/backups/.objects-$stamp.tar" . || return 1
  for f in "trial-$stamp.dump" "citata-$stamp.dump" "objects-$stamp.tar"; do
    mv "/backups/.$f" "/backups/$f" || return 1
  done
  for kind in trial citata objects; do
    ls -1t /backups/"$kind"-* 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do rm -f "$old"; done
  done
  echo "backup $stamp done"
}

failed() {
  rm -f /backups/.trial-* /backups/.citata-* /backups/.objects-*
  echo "backup FAILED; nothing removed" >&2
}

if [ "${1:-}" = now ]; then
  dump || { failed; exit 1; }
  exit 0
fi
while :; do
  now=$(date +%s)
  next=$(date -d "$AT" +%s)
  [ "$next" -gt "$now" ] || next=$(date -d "tomorrow $AT" +%s)
  sleep $((next - now))
  dump || failed
done
