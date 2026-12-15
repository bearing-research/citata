# Running citata in production

This directory runs the citata service on one Linux host with Docker Compose: PostgreSQL 18 (ParadeDB's image by
default), `citata serve` (the read API, the search page and the MCP endpoint `/mcp` for agents), Caddy for HTTPS in
front of your organisation's sign-in service, a loader for the commands that change the database, and nightly
backups with a restore test. It uses nothing a particular cloud provides; any host with Docker works.

The trial app (`trial/deploy/`) is a different thing: a testing tool that calls a model. This is the service alone.

## What you decide first

- **Where it runs.** One host with 4 cores and 8 GB is enough for the load measured below; the database's disk
  needs room for the documents, their index and the nightly backups (keep `BACKUP_KEEP` of each).
- **Who signs people in.** Caddy asks your sign-in service about every request (`forward_auth`): Authelia, Authentik,
  oauth2-proxy, or any service that answers 2xx with the person (and groups) in response headers, and 401 or a
  redirect otherwise. Agents on other machines sign in through the same service, with whatever it offers machines
  (a bearer token, a client certificate).
- **Which database image** (`CITATA_DB_IMAGE`, no default). `paradedb/paradedb` carries pg_search (AGPL-3.0) for
  corpora with a `pdb:*` tokenizer; plain `postgres:18` serves `pg:*` and `cjk_bigram` corpora only.
- **Who confirms versions** (the librarian) and **which date agents answer for** (`X-Citata-As-Of`, below).

## How a request is trusted

1. Caddy removes any `X-Remote-User`, `X-Remote-Groups` and `X-Citata-Proxy-Secret` the client sent.
2. It asks the sign-in service. Without a 2xx answer the request goes no further.
3. It copies the person and groups from the sign-in service's answer into `X-Remote-User` and `X-Remote-Groups`
   and adds the shared secret, `X-Citata-Proxy-Secret`.
4. citata refuses any request without that secret (401), so a client that reaches the service's port some other way
   cannot name a person. `citata serve` will not start on an address other than the local machine's without the
   secret. Each corpus's read rule then decides what the person's groups may read.

The service logs into the database as `citata_app` (`roles.sql`), which reads the knowledge base and writes only
the access log: nothing the service runs can change a provision or switch off the database's controls. Loads,
confirmations and upgrades run as the owner, through the `loader` service, which `up` does not start.

## First start

```
git clone https://github.com/bearing-research/citata && cd citata/deploy
cp .env.example .env            # fill it in: passwords, CITATA_PROXY_SECRET (openssl rand -hex 32),
                                # CITATA_DOMAIN, AUTH_UPSTREAM and the sign-in service's header names
docker compose build
docker compose up -d db
docker compose run --rm loader citata init --pg-search     # without --pg-search on postgres:18
set -a; . ./.env; set +a                                   # roles.sql reads the password from the environment
docker compose exec -T -e CITATA_APP_PASSWORD db \
  sh -c 'psql -v ON_ERROR_STOP=1 -U citata -d citata -v app_password="$CITATA_APP_PASSWORD"' < roles.sql
docker compose up -d
```

Then add corpora and load documents with the loader, as in the main README (`citata corpus add`, `citata fetch`,
`citata convert`, `citata load`, `citata confirm`). Files from this host are passed in with a bind mount:
`docker compose run --rm -v $PWD/texts:/texts loader citata load /texts/...`. Every load is recorded in the
ingestion ledger (`citata trace KEY@DATE` shows where a text came from).

## Connecting agents

An agent's MCP client connects to `https://<CITATA_DOMAIN>/mcp` (streamable HTTP) with the credentials the sign-in
service expects, and with two headers its harness fixes for the whole session, never the model:

- `X-Citata-As-Of: YYYY-MM-DD`, the day every answer is given for (default today);
- `X-Citata-Session: <id>`, which the access log records, so one agent session's searches can be found together.

The tools are the same five as over stdio (`citata mcp`). Over HTTP their descriptions do not list the corpora, as
one server answers everyone; each call still sees only what the caller's groups may read. Each request stands alone
(stateless), so any worker can answer it and a restart loses nothing. An agent that runs on this host can still use
`citata mcp` over stdio as before.

## Updating

```
cd citata && git pull
cd deploy && docker compose build
set -a; . ./.env; set +a
docker compose run --rm backup now                       # a backup first
docker compose run --rm loader citata upgrade            # applies the schema upgrades the new code brings
docker compose exec -T -e CITATA_APP_PASSWORD db \
  sh -c 'psql -v ON_ERROR_STOP=1 -U citata -d citata -v app_password="$CITATA_APP_PASSWORD"' < roles.sql
docker compose up -d
```

`citata upgrade --check` lists what an upgrade would apply. The service refuses to start on a database whose
upgrades are not its own (it says which and what to run), so a forgotten upgrade shows at once instead of as failing
pages. Rolling back the code past an upgrade means restoring the backup taken before it.

## Backups

The `backup` service makes, every night at `BACKUP_AT` (in `CITATA_TZ`), a dump of the database, a tar of the object
store (the original files, by hash) and a tar of the ingestion ledger's files in `deploy/backups/`, and keeps the
newest `BACKUP_KEEP` of each. A failed run removes its partial files, keeps everything older and logs
`backup FAILED`. `docker compose run --rm backup now` makes one at once (it waits if the nightly one is running).
The files are readable by root on the host only: the dump holds the access log, who read what.

**Copy `deploy/backups/` off this host.** A backup on the same disk is lost with the host. Any tool that copies a
directory works: a cron job with `rsync` or `rclone` to another machine or an object store, after `BACKUP_AT`.

**Test the backups.** `docker compose run --rm backup restore-test` restores the newest backup into a scratch
database (dropped afterwards), checks every version's original file in the restored store against its hash, checks
that the ledger tar has a file for every version the restored ledger records, and compares the restored tables' row
counts with the live database. It exits 1 when a file is missing or damaged, the ledger tar is short, a table is
empty in the backup but not live, or the backup has more rows than live. Fewer rows than live is not an error,
since loads after the backup add rows; read the counts it prints. Run it after the
first backup, after each update, and from time to time (a weekly cron job).

To restore for real: stop the service (`docker compose stop citata`), drop and create the `citata` database,
`pg_restore --no-owner` the dump into it, unpack the object and ledger tars into their volumes (as the loader:
`docker compose run --rm -v $PWD/backups:/in loader tar --no-same-owner -C /objects -xf /in/objects-<stamp>.tar`,
the same for `/ledger`), run `roles.sql` again, `docker compose run --rm loader citata verify --ledger`, and start the
service.

## Watching it

- `/healthz` answers 200 when the database answers (503 otherwise) and needs no sign-in; compose's health check
  calls it inside, and Caddy does not serve it outside. An uptime monitor should check the site through the proxy
  (expect the sign-in service's answer, such as 401 or a redirect, not a 5xx).
- A full pool or a statement past `CITATA_STATEMENT_TIMEOUT` answers 503 with `Retry-After`, and over MCP a tool error
  saying the knowledge base is busy; the log says `PoolTimeout` or `QueryCanceled`. Many of them mean too few
  connections (`CITATA_DB_POOL`, `CITATA_WORKERS`) or too small a host.
- `docker compose logs citata`; each container's log is kept to five files of 10 MB. The access log (who searched
  and read what, by session) is the table `kb.access_log`.
- `docker compose run --rm loader citata verify --ledger` finds missing, damaged or orphaned original files and
  ledger records.

## Capacity, measured once

Measured on 15 December 2026, on one machine with 4 cores and 16 GB that also ran the database (ParadeDB 0.27.2,
PostgreSQL 18, in Docker) and the load generator: `citata serve --workers 2`, `CITATA_DB_POOL=10`, a `pdb:jieba`
corpus, requests sent straight to the service (not through Caddy). The mix was 60% searches (the 225 keyword
queries of the Chinese search measurement), 30% provision fetches with one neighbour each side, and 10% version
lists, each simulated user sending its next request as soon as the last returned.

| Library | At once | Requests/s | Median | 95th percentile | Errors |
|---|---|---|---|---|---|
| 2,225 provisions (15 laws) | 1 | 53 | 18 ms | 34 ms | 0 |
| | 10 | 84 to 168 | 56 to 106 ms | 110 to 190 ms | 0 |
| | 40 | 188 | 210 ms | 323 ms | 0 |
| 22,106 provisions (the same 15 laws loaded ten times) | 1 | 23 | 52 ms | 82 ms | 0 |
| | 10 | 89 | 117 ms | 229 ms | 0 |
| | 20 | 97 | 216 ms | 423 ms | 0 |
| | 40 | 61 to 100 | 386 to 669 ms | 763 to 823 ms | 0 |
| | 80 | 68 | 309 ms | 10 s | 51 (503, busy) |

About 100 requests a second filled the 4 cores (the service's processes, the database and the load generator
shared them). An agent answering a question makes 10 to 20 tool calls over half a minute or more, and a person
searching sends a request every few seconds, so this would serve many more people than requests in flight; how
many depends on how they work, which has not been measured. The larger library repeats the same laws, so every
search matches ten times as many provisions as a library of distinct documents would, which makes it a harsh
case. Not measured: through Caddy and a sign-in service, on the hardware a deployment buys, or with a sign-in
service's own latency.
