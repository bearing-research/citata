#!/bin/sh
# Nightly dumps of both databases into /backups (a directory on the VM), kept BACKUP_KEEP_DAYS days.
# Run by compose's backup service; `docker compose run --rm backup now` makes one at once.
# The trial database holds the testers' judgements, which cannot be rebuilt; citata's can be loaded again, but a
# dump restores it in seconds. Copy /backups off the VM yourself (rsync, rclone, ...): a dump on the same disk is
# no backup if the VM is lost.
set -eu
KEEP="${BACKUP_KEEP_DAYS:-14}"
AT="${BACKUP_AT:-03:00}"

dump() {
  stamp=$(date +%Y-%m-%dT%H%M)
  for db in trial citata; do
    tmp="/backups/.$db-$stamp.dump"
    pg_dump -h db -U citata -Fc -f "$tmp" "$db"
    mv "$tmp" "/backups/$db-$stamp.dump"  # a dump that did not finish is never left under a dump's name
  done
  find /backups -maxdepth 1 -name '*.dump' -type f -mtime +"$KEEP" -delete
  echo "backup $stamp done"
}

if [ "${1:-}" = now ]; then
  dump
  exit 0
fi
while :; do
  now=$(date +%s)
  next=$(date -d "$AT" +%s)
  [ "$next" -gt "$now" ] || next=$(date -d "tomorrow $AT" +%s)
  sleep $((next - now))
  dump || echo "backup failed" >&2
done
