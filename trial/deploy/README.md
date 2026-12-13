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
   docker compose run --rm app citata init --pg-search
   docker compose run --rm app citata-trial init
   ```
4. Load the documents into citata (corpora, `citata convert`, `citata load`, `citata confirm`, synonyms), as in
   citata's README: copy the text files to the VM and run the loads with
   `docker compose run --rm -v $PWD/texts:/texts app citata ...`.
5. `docker compose up -d`, then `docker compose run --rm app citata-trial add-tester NAME --admin` prints your
   invite link. Open it on your phone; add the other testers from the 管理 page.

Health: the app's `/healthz` answers 200 when both databases answer and 503 otherwise; compose checks it every
30 s (`docker compose ps` shows it). Caddy does not serve it outside: an uptime monitor of your choice can poll
`https://<TRIAL_DOMAIN>/robots.txt`. Logs: `docker compose logs app`; each container's log is kept to five files of
10 MB.

Backups: the `backup` service dumps both databases every night (`BACKUP_AT`, default 03:00 in `TRIAL_TZ`) into
`trial/deploy/backups/` on the VM and keeps `BACKUP_KEEP_DAYS` (default 14) days of them. The judgements in `trial`
are the only data that cannot be rebuilt. A dump on the VM's own disk is lost with the VM: copy the directory
elsewhere (rsync or rclone from another machine, on a schedule). `docker compose run --rm backup now` makes one at
once. To restore the trial database:

```
docker compose stop app
docker compose exec -T db pg_restore -U citata -d trial --clean --if-exists < backups/trial-<stamp>.dump
docker compose start app
```

Updating: `git pull`, `docker compose build app && docker compose up -d app`, then
`docker compose run --rm app citata-trial init` (the schema file is idempotent).

The image is built from uv's own image (Python 3.14 with uv). CI builds it and starts its commands; a deployment
and the VM's size are not verified.
