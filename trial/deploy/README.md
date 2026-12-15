# Deploying to one VM

Target: a small Linux VM (2 vCPU, 8 GB is an estimate, not measured), Docker with Compose, ports 80 and 443 open,
and a DNS A record for the host name you put in `TRIAL_DOMAIN` pointing at it. Caddy gets the certificate itself.

1. Check out the citata repository.
2. `cp trial/deploy/.env.example trial/deploy/.env` and fill it in: a database password, the host name, the
   model's name, OpenAI-compatible base URL and API key. Never commit `.env`. Then
   `cp trial/deploy/site.example.toml trial/deploy/site.toml` and write the model's system prompt and the pages'
   wording (example questions, placeholders, footer) for your testers; git ignores `site.toml` too.
3. Start the database and build the app:
   ```
   cd trial/deploy
   docker compose up -d db
   docker compose exec db createdb -U citata trial
   docker compose run --rm loader citata init --pg-search
   docker compose run --rm loader citata-trial init
   ```
4. Load the documents into citata, one of two ways:
   - from the files (corpora, `citata fetch`, `citata convert`, `citata load`, `citata confirm`, synonyms, names), as
     in citata's README: copy the text files to the VM and run the loads with
     `docker compose run --rm -v $PWD/texts:/texts loader citata ...`. The loader records each load in the ingestion
     ledger (`CITATA_LEDGER`, its files in the `ledger` volume, its records in the citata database's `ledger`
     schema); `citata trace KEY@DATE` shows where a text came from;
   - or from a knowledge base already loaded and checked elsewhere (a developer's machine): a dump of its database
     and a tar of its object store (`pg_dump -Fc --no-owner`, `tar -C $CITATA_OBJECTS -cf objects.tar .`). Copy both
     to the VM and, instead of `citata init --pg-search` in step 3:
     ```
     docker compose exec -T db pg_restore -U citata -d citata --no-owner < citata.dump
     docker compose run --rm -v $PWD:/in loader tar --no-same-owner -C /objects -xf /in/objects.tar
     docker compose run --rm -v $PWD:/in loader tar --no-same-owner -C /ledger -xf /in/ledger.tar  # if it has a ledger
     docker compose run --rm loader citata verify --ledger
     ```
     The tar is unpacked as the image's user, so the store stays writable for later loads. `pg_restore` reports
     that the schema `paradedb` exists already; that is expected. `citata verify` must say the
     store matches the database. Then `docker compose run --rm loader citata upgrade` brings a dump from an
     earlier citata to the image's schema (a dump older than the ingestion ledger must be rebuilt instead).
5. Make the app's own login, `trial_app` (`TRIAL_APP_PASSWORD` in `.env`), which reads the knowledge base, writes
   only citata's access log, and reads and writes the trial database:
   ```
   set -a; . ./.env; set +a
   docker compose exec -T db psql -v ON_ERROR_STOP=1 -U citata -d citata -v app_password="$TRIAL_APP_PASSWORD" < roles.sql
   ```
   Everything that changes a database (loads, confirmations, `init`) runs as the owner through the `loader`
   service, never through `app`; the app's container does not get the owner's password. These grants were tried
   on PostgreSQL 16 (search, fetch, quote check, the trial pages' writes, and refusals of writes to `kb`), not yet
   on ParadeDB: after the first start, check a search on the site.
6. `docker compose up -d`, then `docker compose run --rm app citata-trial add-tester NAME --admin` prints your
   invite link. Open it on your phone; add the other testers from the 管理 page.

Health: the app's `/healthz` answers 200 when both databases answer and 503 otherwise; compose checks it every
30 s (`docker compose ps` shows it). It says only that the databases answer, not that pages work: the log shows
`PoolTimeout` when the app runs out of connections (raise `TRIAL_DB_POOL`). Caddy does not serve it outside: an uptime monitor of your choice can poll
`https://<TRIAL_DOMAIN>/robots.txt`. Logs: `docker compose logs app`; each container's log is kept to five files of
10 MB.

Backups: the `backup` service makes, every night (`BACKUP_AT`, default 03:00 in `TRIAL_TZ`), a dump of each
database, a tar of citata's object store (the original files) and a tar of the ingestion ledger's files in
`trial/deploy/backups/`, and keeps the newest
`BACKUP_KEEP` (default 14) of each; nothing is removed after a run that failed, and the log says `backup FAILED`.
The judgements in `trial` are the only data that cannot be rebuilt. A backup on the VM's own disk is lost with the
VM: copy the directory elsewhere (rsync or rclone from another machine, on a schedule). `docker compose run --rm
backup now` makes one at once.

To restore the trial database on a running deployment:

```
set -a; . ./.env; set +a
docker compose stop app
docker compose exec -T db pg_restore -U citata -d trial --clean --if-exists < backups/trial-<stamp>.dump
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U citata -d citata -v app_password="$TRIAL_APP_PASSWORD" < roles.sql
docker compose start app
```

On a new VM, before step 5 above (instead of step 4, and of `citata init` and `citata-trial init` in step 3):

```
docker compose up -d db
docker compose exec db createdb -U citata trial
docker compose exec -T db pg_restore -U citata -d citata --no-owner --no-acl < backups/citata-<stamp>.dump
docker compose exec -T db pg_restore -U citata -d trial --no-owner --no-acl < backups/trial-<stamp>.dump
docker compose run --rm -v $PWD/backups:/backups loader tar --no-same-owner -C /objects -xf /backups/objects-<stamp>.tar
docker compose run --rm -v $PWD/backups:/backups loader tar --no-same-owner -C /ledger -xf /backups/ledger-<stamp>.tar
docker compose run --rm loader citata verify --ledger
```

`pg_restore` of citata reports that the schema `paradedb` exists already; that is expected (the image makes it).
`--no-acl` leaves out the grants to `trial_app`, which does not exist yet: step 5 makes it and grants again.

Updating: `git pull`, `docker compose build app loader`, `docker compose run --rm backup now`,
`docker compose run --rm loader citata upgrade` (citata's schema upgrades; `citata mcp`, which every answer runs,
refuses a database without them), `docker compose run --rm loader citata-trial init` (the trial schema file is
idempotent, and the new code may need what it adds), `roles.sql` again as in step 5, then `docker compose up -d app`.
The first `citata upgrade` on a database made before upgrades existed only records it as at the baseline.

The image is built from uv's own image (Python 3.14 with uv). CI builds it and starts its commands; a deployment
and the VM's size are not verified.
