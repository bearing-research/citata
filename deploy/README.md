# Running citata in production

This directory runs the citata service on one Linux host with Docker Compose: PostgreSQL 18 (with pg_textsearch, or
ParadeDB's image), `citata serve` (the read API, the search page and the MCP endpoint `/mcp` for agents), oauth2-proxy
signing people in through your organisation's OpenID Connect provider, Caddy for HTTPS, a loader for the commands
that change the database, and nightly backups with a restore test. `compose.casdoor.yaml` adds a provider of its
own, Casdoor, for an organisation without one. It uses nothing a particular cloud provides; any host with Docker
works.

The trial app (`trial/deploy/`) is a different thing: a testing tool that calls a model. This is the service alone.

## What you decide first

- **Where it runs.** One host with 4 cores and 8 GB is enough for the load measured below; the database's disk
  needs room for the documents, their index and the nightly backups (keep `BACKUP_KEEP` of each).
- **Who signs people in.** Any OpenID Connect provider (`OIDC_ISSUER`): the organisation's own (Keycloak,
  Authentik, Authelia, Entra ID, ...) or Casdoor run here (below). It must put the person's groups in a claim
  (`groups` by default), since corpora are read by group. People sign in in the browser; agents bring a token from
  the same provider ("Signing in", below).
- **Which search, so which database image.** By default the database is PostgreSQL 18 with
  [pg_textsearch](https://github.com/timescale/pg_textsearch) (Tiger Data, PostgreSQL licence), built here from
  `postgres/Dockerfile`: every licence in it is permissive. It ranks `bm25:cjk_bigram` corpora (Chinese, Japanese,
  Korean) and `bm25:english` ones by BM25, and serves `pg:*` and `cjk_bigram` corpora too. It also has two Chinese
  word splitters, zhparser (SCWS, PostgreSQL licence) and pg_jieba (BSD), for `bm25:zhparser` and `bm25:jieba`
  corpora; on the developers' 75 Chinese questions a jieba-style splitter did no better than the bigrams, so
  `bm25:cjk_bigram` stays the suggestion for Chinese. `compose.paradedb.yaml`
  puts ParadeDB's image there instead, for `pdb:*` corpora (pg_search, AGPL-3.0: unmodified, it asks little of a
  deployment that does not hand the image to others, but have your counsel confirm; high availability needs its
  commercial edition). Use one or the other: ParadeDB's image has no pg_textsearch.
- **Who confirms versions** (the librarian) and **which date agents answer for** (`X-Citata-As-Of`, below).

## How a request is trusted

1. Caddy removes any `X-Remote-User`, `X-Remote-Groups` and `X-Citata-Proxy-Secret` the client sent.
2. `/oauth2/*` (signing in and out) goes to oauth2-proxy.
3. `/mcp` and its metadata (`/.well-known/oauth-protected-resource/mcp`) go straight to citata, which checks the
   bearer token itself: signed by the provider (its published keys), issued by `OIDC_ISSUER`, for
   `https://<CITATA_DOMAIN>/mcp` (the token's audience), not expired. The person and groups come from the token's
   claims; headers cannot add to them. Without a valid token the answer is 401 with the address of the metadata,
   which tells an MCP client where to sign in (RFC 9728).
4. Everything else is first sent to oauth2-proxy (`forward_auth`). A browser without a valid sign-in is sent to
   the provider's sign-in page and back. With one, Caddy copies the person (`preferred_username`) and groups into
   `X-Remote-User` and `X-Remote-Groups`.
5. Caddy adds the shared secret, `X-Citata-Proxy-Secret`. citata refuses any request without it (401), so a client
   that reaches the service's port some other way cannot name a person. `citata serve` will not start on an
   address other than the local machine's without the secret. Each corpus's read rule then decides what the
   person's groups may read.

The service logs into the database as `citata_app` (`roles.sql`), which reads the knowledge base and writes only
the access log: nothing the service runs can change a provision or switch off the database's controls. Loads,
confirmations and upgrades run as the owner, through the `loader` service, which `up` does not start.

## First start

```
git clone https://github.com/bearing-research/citata && cd citata/deploy
cp .env.example .env            # fill it in: passwords, CITATA_PROXY_SECRET (openssl rand -hex 32),
                                # CITATA_DOMAIN, the provider (OIDC_*), OAUTH2_PROXY_COOKIE_SECRET
docker compose build
docker compose up -d db
docker compose run --rm loader citata init --bm25          # --pg-search instead with compose.paradedb.yaml
set -a; . ./.env; set +a                                   # roles.sql reads the password from the environment
docker compose exec -T -e CITATA_APP_PASSWORD db \
  sh -c 'psql -v ON_ERROR_STOP=1 -U citata -d citata -v app_password="$CITATA_APP_PASSWORD"' < roles.sql
docker compose up -d
```

With Casdoor, do "Casdoor" below before the last line. Then add corpora and load documents with the loader, as in the main README (`citata corpus add`, `citata fetch`,
`citata convert`, `citata load`, `citata confirm`). Files from this host are passed in with a bind mount:
`docker compose run --rm -v $PWD/texts:/texts loader citata load /texts/...`. Every load is recorded in the
ingestion ledger (`citata trace KEY@DATE` shows where a text came from).

## Signing in

Register at the provider:

- **One application for the browser sign-in** (a confidential client): redirect URI
  `https://<CITATA_DOMAIN>/oauth2/callback`, the code flow with PKCE, scopes `openid profile`; its ID token must carry
  `preferred_username` and the groups claim. Its client ID and secret are `OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET`.
- **Agents acting for a person** use an MCP client (most agent harnesses have one) pointed at
  `https://<CITATA_DOMAIN>/mcp`. On the first 401 it reads the metadata, sends the person to the provider's sign-in
  page, and uses the token it gets, issued in that person's name with the audience
  `https://<CITATA_DOMAIN>/mcp` (the client sends it as `resource`, RFC 8707). The access log records the person and
  the client (`detail.client`, the token's `azp`), so it shows which agent read what for whom. The client needs a
  client ID at the provider: register one per agent harness (redirect URI as the harness documents), or let
  clients register themselves where the provider offers dynamic registration. The access token itself must carry
  the person (`preferred_username`, else `sub`: `OIDC_USER_CLAIMS`; never a display name, which is neither unique
  nor fixed) and groups (`OIDC_GROUPS_CLAIM`). A provider that puts something other than the requested resource in
  the token's audience needs `OIDC_AUDIENCE`; `OIDC_SCOPE` makes a scope required (403 without it).
- **Anyone the provider signs in can read every corpus whose read rule is `all`.** So the provider must not let
  strangers make accounts: turn self sign-up off, or keep citata's application to an organisation whose accounts
  you make or bring in from your directory.
- **Agents that run unattended** (a nightly check, say) are service accounts: an application of their own with the
  client-credentials grant. Their token names the application, not a person, and usually has no groups, so they
  read only corpora whose read rule is `all` unless the provider gives the application groups.

Two headers the harness fixes for a whole agent session, never the model:

- `X-Citata-As-Of: YYYY-MM-DD`, the day every answer is given for (default today);
- `X-Citata-Session: <id>`, which the access log records, so one agent session's searches can be found together.

The tools are the same five as over stdio (`citata mcp`). Over HTTP their descriptions do not list the corpora, as
one server answers everyone; each call still sees only what the caller's groups may read. Each request stands alone
(stateless), so any worker can answer it and a restart loses nothing. An agent that runs on this host can still use
`citata mcp` over stdio as before.

A browser sign-in is renewed with the provider every `OAUTH2_PROXY_COOKIE_REFRESH` (1 hour) and lasts at most
`OAUTH2_PROXY_COOKIE_EXPIRE` (12 hours); then the browser goes back to the provider, which signs the person in
again without a prompt while its own session lasts. `/oauth2/sign_out` ends citata's; the provider's session is the
provider's. A person disabled at the provider, or moved to other groups, is caught at the next renewal: within the
hour in the browser, and for an agent when its access token expires (keep the provider's access token lifetime
short, an hour, and let agents renew with refresh tokens, which the provider refuses once the person is disabled).

## Casdoor

[Casdoor](https://casdoor.org) (Apache-2.0) is an OpenID Connect provider with its own accounts and with sign-in
through WeCom, DingTalk, Lark and other services built in. `compose.casdoor.yaml` runs it on this host, behind the
same Caddy on a second host name, with its database on the same PostgreSQL server (its own login, `casdoor.sql`)
and in the nightly backups. Inside compose its host name reaches Caddy directly, so citata and oauth2-proxy fetch
its keys without leaving the host.

```
# in .env: COMPOSE_FILE=compose.yaml:compose.casdoor.yaml, CASDOOR_DOMAIN (a second DNS record to this host),
# CASDOOR_TAG, CASDOOR_ADMIN_PASSWORD, CASDOOR_DB_PASSWORD, and OIDC_ISSUER=https://<CASDOOR_DOMAIN>
set -a; . ./.env; set +a
docker compose exec -T -e CASDOOR_DB_PASSWORD db \
  sh -c 'psql -v ON_ERROR_STOP=1 -U citata -d citata -v casdoor_password="$CASDOOR_DB_PASSWORD"' < casdoor.sql
docker compose up -d casdoor proxy
```

Then, in Casdoor's console at `https://<CASDOOR_DOMAIN>` (user `admin`, `CASDOOR_ADMIN_PASSWORD`; change it there):

1. Add an organisation for your people (the built-in one takes no new users) and its groups (the names corpora's
   read rules use).
2. Add an application in that organisation: redirect URI `https://<CITATA_DOMAIN>/oauth2/callback`; grant types
   authorization code and refresh token (and client credentials if service accounts use it); token format
   `JWT-Custom` with the token fields `Name` and `Groups` and the group format `Name`, so tokens carry `name` and
   `groups` as names. Set the token's lifetime to 1 hour ("Token expire", in hours; Casdoor's default is a week),
   so a person you disable loses agents' access within the hour. Turn **sign-up off** on it (Casdoor allows it by default; anyone could then make an account
   and sign in). Put its client ID and secret in `.env` (`OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`). Tokens name the
   person by `name`, the account name (`compose.casdoor.yaml` sets that).
3. Add the people (below), or copy them from WeCom (below), and put each in their
   groups. Casdoor takes users only into an organisation that already has an application, hence this order.
4. `docker compose up -d`, and sign in at `https://<CITATA_DOMAIN>`.

Agents' MCP clients: register each agent harness as an application of its own in the same organisation (as in
step 2, with the redirect URI the harness documents, and sign-up off), and give the harness that client ID. Casdoor
can let clients register themselves (the organisation's dynamic client registration setting, at
`/api/oauth/register?organization=<name>`), but as of v4.37.0 its metadata does not advertise that endpoint, so
MCP clients do not find it, and the applications it makes issue groups as `<organisation>/<group>`, which match no
read rule. Leave it off.

Casdoor's own pictures are served from itself (`staticBaseUrl` cleared), not from its CDN. Its dump is checked for
readability by `restore-test`; restoring it is a `pg_restore` into a new `casdoor` database owned by `casdoor`.

### Managing people in Casdoor

Without WeCom, DingTalk, Lark or a directory connected, Casdoor's own accounts are the list of people. An admin
does all of it in the console at `https://<CASDOOR_DOMAIN>` (Users, Groups and Applications in the menu), in the
organisation made above:

- **Add a person:** Users, Add; the account name (the name the access log shows: choose a scheme, such as
  pinyin, and keep to it), display name, and a temporary password; under Groups, the groups whose corpora they may
  read. Hand them the password by a channel of your own; they change it in their profile after signing in. Casdoor
  sends e-mail (and so "forgot password") only once an e-mail provider is set up in it.
- **Change what someone may read:** edit their groups. It takes effect at their next renewal (within the hour).
- **Reset a password:** the user's page, Password. Their existing sign-ins carry on until the next renewal.
- **Remove a leaver:** the user's page, turn **Is forbidden** on. Within the hour their browser is sent back to a
  sign-in that refuses them, and their agents' refresh tokens are refused. Disable rather than delete: the access
  log keeps the account name, and a deleted name could later be given to someone else.
- **Register an agent tool:** an application of its own (above), with its client ID given to the tool's owner;
  remove the application to cut the tool off.
- **A service account** (an unattended agent): an application with the client credentials grant; its token
  names the application. Remove the application, or change its secret, to stop it.

Groups are names the corpora's read rules use (`citata corpus add --read-rule <group>`); a corpus read by `all`
needs no group. Casdoor can also import users from a spreadsheet and require a second factor (an authenticator
app); neither has been tried with this kit.

Tried on 15 December 2026 with the kit in compose: a person turned to Is forbidden kept the site until the next
renewal and was then sent to a sign-in that refused them, and their agent's refresh token was refused.

### People from WeCom

Where the organisation's staff list is in WeCom (企业微信), Casdoor can copy it and let people sign in with WeCom,
so that no one is added by hand. Written from Casdoor's code (v4.37.0) and its documentation and WeCom's API
documentation; not tried with a real WeCom organisation. What WeCom asks of the deployment:

- **A domain of the organisation's own.** WeCom accepts sign-in only on a trusted domain owned by the same entity
  as the WeCom organisation, verified in WeCom. `CASDOOR_DOMAIN` must be such a domain.
- **A fixed outgoing address.** Casdoor calls WeCom's API from this host; WeCom answers only addresses listed as
  trusted IPs (企业可信IP), and one address serves one WeCom organisation.

In WeCom's admin console (管理后台), a WeCom admin:

- **A.** Creates a self-built app (应用管理, 自建) and notes its AgentId and Secret, and the organisation's Corp ID
  (我的企业).
- **B.** Sets the app's **visible scope** (可见范围) to the people who may use the knowledge base. Casdoor copies only
  them and refuses a WeCom account it has not copied (provider, below), so the visible scope is who may use the
  service.
- **C.** Adds the host's outgoing address as a trusted IP, `CASDOOR_DOMAIN` as the trusted domain for web sign-in
  (网页授权及JS-SDK, with WeCom's verification file), and the same domain as the callback domain of WeCom sign-in
  (企业微信授权登录, Web网页).

In Casdoor, in the organisation made above, after its application (step 2 of the setup):

- **The provider.** Providers, Add: category OAuth, type WeCom, sub type Internal, method Normal (WeCom's sign-in
  page, where a person scans a QR code with WeCom); client ID the Corp ID, client secret the app's Secret, agent ID
  the AgentId. Add it to the application's providers with sign-up off on that row too, and leave its binding rule
  as it is (adding Name would let a WeCom account that was not copied take over an account of the same name).
- **The copy.** Syncers, Add: type WeCom, the organisation, Corp ID and a secret; Test Connection (it only fetches
  a token: it does not show that people can be listed); turn it on with a sync interval (in seconds: 3600 for
  hourly), and check after the first copy that people arrived. WeCom documents its list of member IDs as callable
  only with the contact-sync secret (通讯录同步, under 管理工具), which Casdoor falls back on when the app may not
  list departments' members: if the app's Secret copies no one, use that secret instead (not tried). A new
  self-built app is not given people's e-mail or mobile number, which citata does not need.

What a copy does, as Casdoor's code reads:

- A new person gets the account name and ID of their WeCom userid, their name as display name, whatever else
  WeCom gives (e-mail, phone, title, picture), the link to their WeCom account, and the groups of their
  departments.
- **Is forbidden** follows WeCom: on for anyone WeCom marks disabled, not yet activated or quit, and for anyone
  the copy no longer finds (gone, or out of the visible scope), unless they are a Casdoor admin or were not added
  by this syncer; off again when they return. A copy that finds no one at all forbids no one. A forbidden person's
  sessions and tokens are ended at once.
- **So manage copied people in WeCom, not in Casdoor.** A leaver is removed in WeCom or from the app's visible
  scope; a hand setting of Is forbidden in Casdoor, or a hand change to a copied field (display name, e-mail,
  phone, title, picture), is undone by the copies (within two). Accounts made by hand are not touched.
- **Groups.** Departments become groups named by their WeCom department number (names are not unique), with the
  department's name as display name. A person's groups are set only when they are first copied: later copies keep
  them as they are, so a move between departments is not copied, and groups an admin gives by hand stay (as long
  as the syncer's table columns stay at their defaults, which do not include groups). Tokens list the department
  numbers among the groups. So use the visible scope for who may sign in, corpora read by `all` for what everyone
  signed in may read, and groups given by hand for anything narrower; no read rule needs a department number. A
  person who should no longer read a narrower corpus is taken out of its group by hand.

Account names are WeCom userids, so the access log names people by them. Copied people have no Casdoor password
unless an admin gives one.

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

**From a kit before 16 December 2026**, which chose the database image with `CITATA_DB_IMAGE`: that setting is gone
and the database is now built from `postgres/` with pg_textsearch. A deployment on ParadeDB keeps it by setting
`COMPOSE_FILE=compose.yaml:compose.paradedb.yaml` in `.env` (with `compose.casdoor.yaml` between them where it is
used) before `docker compose build`; otherwise its database would start on the new image, without pg_search. One
on plain `postgres:18` moves to the new image as it is, then adds BM25 with
`docker compose run --rm loader citata add-search bm25`, changes a corpus's tokenizer
(`UPDATE kb.corpus SET tokenizer = 'bm25:cjk_bigram' WHERE corpus_key = ...` as the owner) and runs
`citata reindex`.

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
  (expect a redirect to `/oauth2/sign_in`, not a 5xx; with Casdoor, check its site too).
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

This was measured on ParadeDB, before the default became pg_textsearch (`bm25:cjk_bigram`), and has not been
repeated on it. One process without load, on the 225 queries over 6,108 articles, `bm25:cjk_bigram` answered in
10 ms at the median and 160 ms at the 95th percentile.

About 100 requests a second filled the 4 cores (the service's processes, the database and the load generator
shared them). An agent answering a question makes 10 to 20 tool calls over half a minute or more, and a person
searching sends a request every few seconds, so this would serve many more people than requests in flight; how
many depends on how they work, which has not been measured. The larger library repeats the same laws, so every
search matches ten times as many provisions as a library of distinct documents would, which makes it a harsh
case. Not measured: through Caddy and oauth2-proxy, on the hardware a deployment buys, or with the provider's own
latency (a browser asks the provider only at sign-in; citata fetches its keys once and keeps them).
