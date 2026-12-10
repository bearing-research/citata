# citata: notes for coding agents

Read this before changing anything. It records what the owner has decided, what the repository holds, and what has not been shown yet.

## What this is

citata is a knowledge base service for text that is cited precisely: laws, standards, codes, guides, papers. It stores each document as a work with versions, splits every version into addressable provisions, and serves them through tools (fetch by citation, full-text search, version history, related provisions), a read API and a search page.

The design document is kept outside this repository (owner's decision, 10 December 2026); do not add one here. These notes, the README and the docstrings describe what is built.

This repository is public and the tool is general. Keep it that way: nothing about a particular organisation, its people, its systems or its plans belongs here. A deployment's corpora, sources and settings live with that deployment.

Phase 1 is built: splitter profiles with their checks, conversion of Word and PDF files to text, the citation parser, built-in full-text search, the four MCP tools, the read API and the search page. The `legal_zh` splitter and the conversion have been tried on real public documents (below, "Where the work stands"); nothing real has been loaded into a database or searched.

## Rules

These come from the owner (9 December 2026). Do not relax them.

1. **No working data, ever.** The service holds public documents, an organisation's own reference material, and write-ups that an owning system has already checked and approved for sharing. Case files, client records and anything identifiable stay in the system they belong to. Tests use small texts written for the tests, or public documents.
2. **No secrets** in the repository or in chat. Keys and passwords live in `.env`, which git ignores. Never print them.
3. **No model calls when the service is queried.** Search is fetch by citation and full-text. This is a guide, not a hard rule, and it does not cover loading: the loading pipeline may use a model (OCR on scans, for example). Adding a query-time model call, such as embeddings, is the owner's decision.
4. **Corpora are data, not code.** Nothing in the schema, the tools or the search names a particular corpus. A new body of text is a row in `kb.corpus` and, if its numbering is new, a splitter profile.
5. **One deployment per organisation.** Reuse the code; never put two organisations' content in one database.
6. **Versions and provisions are append-only.** A citation key must resolve to the same words forever. The database enforces this (`src/citata/schema/kb.sql`); do not weaken those triggers.
7. **Infrastructure is PostgreSQL 18 and an object store.** No cloud vendor's proprietary services.
8. **Be exact about what has been shown.** How accurately documents split into provisions has been measured only for `legal_zh`, on the documents listed under "Where the work stands". Mark unverified claims as unverified.

## Layout

| Path | Contents |
|---|---|
| `src/citata/schema/kb.sql` | The content model: corpus, work, version (with its file's hash and media type), provision, asset, synonym, relation, external link, access log, with the append-only and confirmation controls; `kb.versions_on(date)` (the one version of each work in force that day, the latest where a corpus without dates or confirmation leaves several open; in a dated corpus a version without a start date counts from its version date) and `kb.provisions_on(date)`; a corpus's read rule is `all` or one group's key. The SQL lives inside the package so an installed wheel can run `citata init` |
| `src/citata/schema/selftest.sql` | Self-test of the controls in `kb.sql`; run it after any schema change |
| `src/citata/schema/search.sql` | The tsvector index (`kb.search_doc`) for `pg:<config>` and `cjk_bigram` corpora: derived data, rebuildable, not append-only |
| `src/citata/schema/pg_search.sql` | Optional ParadeDB pg_search BM25 index (`kb.search_text`) for corpora whose tokenizer is `pdb:<name>`: one pair of fields per tokenizer (jieba unaliased; `icu` and `english` aliased). A new language is a new aliased pair, no code change. Only where the extension is installed (`citata init --pg-search`). Tested in CI on ParadeDB 0.27.2 |
| `src/citata/split/` | Splitter profiles (`legal_zh`, `decimal`, `headings`), the general checks every split must pass, and each profile's own checks and pinpoint (款, 项, numbered items). `legal_zh` stores article paths in Chinese numerals (第1条 becomes 第一条) |
| `src/citata/convert.py` | Word (`python-docx`) and PDF (`pdfplumber`) to text, one paragraph per line, for a person to proofread before loading (`citata convert`). Word: text inside content controls, smart tags, tracked insertions, hyperlinks and simple fields is read, tracked deletions are not; a table inside a cell stays in the cell. PDFs: paragraphs rebuilt from indents, short lines and spacing (margins measured apart for odd and even pages where they differ); two-column pages read column by column, lines across both columns in between; running headers dropped, and page numbers where they are the outermost line and count on from page to page or stand apart from the text; tables as tab-separated rows; Kangxi radicals replaced. Warns about pages with no text layer and Word's automatic numbering. Optional extra `convert` (also in the `dev` group) |
| `src/citata/cite.py` | Citation parser: `KEY@DATE#PATH`, `KEY#PATH`, `《title》第十条第二款`, `title第18条`, `KEY 5.3.2`. The first two are strict: the key is never looked up as a title |
| `src/citata/search.py`, `tokenize.py` | Search, chosen by the corpus's tokenizer: `pdb:<name>` (ParadeDB BM25), `pg:<config>` (PostgreSQL text search configurations: stemming and stop words per language) and `cjk_bigram` (the only tokeniser in Python, for Chinese, Japanese and Korean without ParadeDB). The only modules that know how search is stored |
| `src/citata/load.py` | Corpus, load (refused unless the file passes its profile's checks), confirm (ends the replaced version), end, relations, synonyms, reindex |
| `src/citata/service.py` | The four tools (`kb_search`, `kb_get`, `kb_versions`, `kb_related`) and the quote check, over a `Session` (person, groups, session id, `as_of`); read rules and the access log. `kb_related` carries a relation or external link made on an article to the same article of the work's other published versions while its wording is unchanged (`lineage`: same path, or renumbered with the same wording), naming the provision it was made on in `made_on`; where the wording changed, the link stays with its version (owner's choice, 10 December 2026) |
| `src/citata/lineage.py` | Which article of one version is which of another when an amendment renumbers: same path and wording; the same wording under a new number (only where it occurs once in each version); then similar text (character pairs in common, at least half); then the same path where the numbering has not shifted. `kb_versions` reports `moved` (with `text_changed`), `kb_get`'s `superseded_by` names the article under its new number, and links follow the first two steps. Wording is the body without its label (`Segment.label`: 第十条, 3.1.2, a Markdown heading), hashed into `kb.provision.wording_hash` at load |
| `src/citata/mcp_server.py`, `web.py`, `schemas.py`, `cli.py` | MCP server (stdio, MCP Python SDK 2.x), read API and search page (FastAPI; response models in `schemas.py`, OpenAPI at `/openapi.json`, `/docs` off because it loads from a CDN), command line (Typer; `citata --help`) |
| `src/citata/objstore.py`, `verify.py` | Original files by SHA-256 in a directory (`CITATA_OBJECTS`, one per database), written once: a private temporary file, fsync, read-only, then a hard link, which never replaces an existing file, so concurrent writers of the same bytes are safe; the directory is synced after the link, so the name survives a crash. Every read is checked against the hash. A load stores its file last, inside its transaction, so no version names a file the store lacks. `citata verify` finds missing, damaged and orphaned files (an orphan is left only if a commit fails after the file is stored); `--remove-orphans` deletes orphans and temporary files older than a grace period, never a damaged or named file. A load holds the object's PostgreSQL advisory lock (`objstore.lock_key`) shared from just before it stores the file until it commits; removal takes it exclusively and checks the database again, so a file a load is about to name is never deleted. A load reads its file once: the stored bytes are the split bytes. The read API serves a version's file at `/api/source` |
| `tests/` | Tests; `tests/texts/` holds the texts written for them. `conftest.py` holds every fixture more than one test file uses (the test texts, databases with and without the schema, a connection, the test corpus and regulation, the object store, a `Service`, two loaded knowledge bases) and chooses the server (`CITATA_TEST_DB`): with no `PGHOST` and Docker running, a ParadeDB PostgreSQL 18 container started by testcontainers, so every test runs, pg_search included; otherwise the server libpq finds, where `test_pg_search.py` runs only with `CITATA_TEST_PG_SEARCH=1`. `test_e2e.py` (marker `e2e`) runs the installed `citata` as separate processes: loads through the command line, then `citata serve` over HTTP and `citata mcp` over stdio with the MCP SDK's client |
| `.pre-commit-config.yaml` | Every lint and format check: file hygiene, ruff check and ruff format (`ruff-pre-commit`), ty (`ty-pre-commit`, which resolves the project's dependencies). Keep the ruff and ty revs equal to `uv.lock` |
| `.github/workflows/pre-commit.yml`, `ci.yml` | CI: pre-commit on all files; the tests on `postgres:18`, again on `paradedb/paradedb:0.27.2-pg18` with the pg_search tests, and once more through testcontainers with no server given, as on a developer's machine. `actions/checkout@v7` (v6.0.3+) handles the SHA-256 object format itself; `astral-sh/setup-uv` is pinned to a full version (it has no major tags since v8), `actions/cache@v6` |

## Commands

```
uv sync
uv run pre-commit install           # once: lint on every commit
uv run pre-commit run --all-files   # every check: ruff check and format, ty, file hygiene
uv run pytest                       # Docker running and no PGHOST: starts its own ParadeDB container; runs everything
CITATA_TEST_DB=server uv run pytest # or use the server libpq finds (PGHOST, ...); makes and drops its own databases
uv run pytest -m 'not e2e'          # skip the end-to-end tests
createdb citata_selftest
psql -v ON_ERROR_STOP=1 -d citata_selftest -f src/citata/schema/kb.sql -f src/citata/schema/search.sql -f src/citata/schema/selftest.sql
```

The command line is `uv run citata --help`; the README has a walk-through. CI runs the suite on PostgreSQL 18 (plain, ParadeDB's image, and through testcontainers). Locally, Docker is the easy path: the first run pulls the ParadeDB image (about 1.6 GB unpacked), after which a run takes about half a minute. Without Docker, any PostgreSQL 16 or later passes the tests except the pg_search ones. The schema self-test needs `psql` on the PATH in both cases. In a cloud development container, `dockerd` may need starting by hand (`sudo dockerd &`).

## Conventions

- Python is managed with uv; dependencies in `pyproject.toml`, pinned in `uv.lock`. The build backend is `uv_build`. Development tools (pytest, pre-commit, ruff, ty, httpx2 for the test clients, testcontainers) are in the `dev` group. `.python-version` is 3.14; the code supports 3.12+ (`requires-python`).
- Tests fail on any DeprecationWarning, PendingDeprecationWarning, FutureWarning or ResourceWarning (`filterwarnings` in `pyproject.toml`; the end-to-end processes get the same through `PYTHONWARNINGS`): fix them, do not filter them out. The HTTP client for tests is `httpx2` (Starlette's TestClient prefers it).
- Test fixtures: a fixture used by more than one test file goes in `tests/conftest.py`; one used by a single file stays in that file. Tests never import from `conftest.py`: anything they share (a path, a value, a helper) is a fixture. Whatever a fixture opens it closes, drops or restores (use `monkeypatch` for environment variables). A test that needs its own object store takes `store`.
- `pre-commit run --all-files` must pass; all linting goes through it, locally and in CI. It only sees files git tracks, so `git add` new files before running it. Absolute imports only.
- The read API is FastAPI. Every route calls the same `Service` method as an MCP tool; do not put logic in a route. Nothing may load from a CDN.
- The command line is Typer (`src/citata/cli.py`), one function per command with `Annotated` options; it only parses arguments and calls `load`, `db`, `split`, `convert`, `verify` or the servers, and writes no file except the text `convert` returns. A refused write exits 2 without a traceback, whether citata, the database's own controls or the object store refused it; a failed `check` exits 1. Tests run it with `typer.testing.CliRunner` (`tests/test_cli.py`).
- The MCP SDK is 2.x (`mcp.server.mcpserver.MCPServer`; `FastMCP` is gone).
- A new splitter profile goes in `src/citata/split/`, is registered in `get_profile`, has checks that fail on gaps and repeats, and has tests with a passing text and a failing one.
- Connections are autocommit; writes that belong together use `conn.transaction()`.
- Schema files have no number prefixes; the order they run in is `SCHEMA_FILES` in `src/citata/db.py` (`kb.sql`, `search.sql`, then optionally `pg_search.sql`).
- Plain SQL, no ORM. A control that must hold even if application code is wrong goes in the database, then in `src/citata/schema/selftest.sql`.
- Code comments, docstrings and these notes are in English. What a deployment's users read is in their language and belongs to configuration.

## Not yours to decide

Ask the owner.

- Adding vectors or any query-time model call.
- Who confirms versions (the librarian) in a deployment, and who owns the service.
- Which date a deployment's sessions use as `as_of`.
- Whether a deployment uses ParadeDB `pg_search` (AGPL-3.0) or the fallback. The fallback is PostgreSQL's built-in full-text search with `pg_jieba` or `zhparser`; keep search behind one interface so the switch stays small.

## Where the work stands

Built (phase 1, 10 December 2026), tested on texts written for the tests and, where a bullet says so, on real public documents:

- Splitter profiles `legal_zh` (编/分编/章/节 headings, 条 provisions, 款/项 pinpoints; checks: articles 1..N with 之一 allowed, headings numbered within their parent, no text between a heading and the next article, table of contents matches the body), `decimal` (3 / 3.1 / 3.1.2, 1.0.1, appendices A.0.1; numbered list items stay in their clause) and `headings` (Markdown; paths are heading chains). Every split must rejoin to the source exactly.
- Loading text and Markdown files only. Word and PDF are converted first with `citata convert`; HTML conversion is not built, nor is OCR for scans.
- `legal_zh` tried on real documents (10 December 2026), all public: 36 Word files from the national law database (laws including the Civil Code, Criminal Law and both procedure laws, administrative regulations, judicial interpretations, local regulations) and 48 auditing standards published as PDFs. All 84 pass the checks. Evidence that passing means split correctly: (1) for the 12 laws whose PDF also passes, the Word and PDF splits have the same articles with the same words (2,035 articles; full-width digits aside), except the last article of 7 PDFs, which runs on into the document the gazette prints after the law; (2) for the 48 standards, the article count equals the highest article number in an independent raw extraction (`pdftotext`), so no final article was merged into the one before; (3) 40 articles picked at random and read by hand were split correctly. Bugs this found and fixed: chapters numbered through a whole book, titles wrapped onto a second line (in the body and the table of contents), the unnumbered 附则 heading, annexes and appendices after the last article, zero-width spaces on blank lines. A wrapped title is accepted only under a heading line of ten characters or more and not when it opens with a bracket; other text under a heading fails the checks. Not shown: an article whose text happens to start a line with 第X条 and a space, mid-sentence, would be cut, and the sequence check catches it only when the number is out of order.
- Conversion of PDFs is weaker than of Word files: the national database had PDFs for 26 of the 28 laws tried first; 10 have no usable text (9 scans with no text layer, 1 whose text layer does not decode), 12 split like the Word file, and 4 fail the checks (a note or title set across the columns read out of place, a book printing the law twice). Checks do not catch everything: in 7 passing PDFs the last article carries the document printed after the law.
- Renumbered articles (10 December 2026): `lineage` tried on six pairs of consecutive versions of four laws from the national database (会计法 2017/2024, 公司法 2013/2018 and 2018/2023, 民事诉讼法 2017/2021 and 2021/2023, 证券法 2014/2019). Matching by number reports 42 of 52, 218 of 218, 270 of 284 and 221 of 240 articles as changed in the renumbering amendments; with `lineage`, 民事诉讼法 2017/2021 has 236 articles moved with the same words, 31 moved and reworded, 1 changed in place. The reworded pairs with the lowest similarity (0.50 to 0.58: 43 pairs in 公司法, 证券法 and 会计法) were read by hand: all but one or two penalty clauses of 证券法, which share boilerplate, are the same article. Pairs above that band and the exact-wording moves were not all read.
- Search: languages are tokenised by the database, not by citata (owner's choice, 10 December 2026: ParadeDB pg_search first, the bigrams only as a fallback; no model tokenisers such as Hugging Face `tokenizers`, which cut text into a model's vocabulary, not into searchable words). A corpus's `tokenizer` is `pdb:<name>` (ParadeDB BM25 field pair; shipped `jieba`, `icu`, `english`), `pg:<config>` (any PostgreSQL text search configuration, such as `pg:english`) or `cjk_bigram` (Chinese, Japanese, Korean on plain PostgreSQL). Every word is required, synonyms widen a word. The tsvector index (`pg:*`, `cjk_bigram`) inherits PostgreSQL's limits, positions up to 16383 and 256 per lexeme: phrases past them are missed, and a load warns about each provision that goes past them; ParadeDB has no such limit. `pdb:*` passes its tests in CI on ParadeDB 0.27.2 (PostgreSQL 18). ParadeDB tokenizer options are separate arguments (`pdb.jieba('a=b', 'c=d')`); one comma-separated string is refused. `pg_jieba` and `zhparser` are not used.
- Search measured once (10 December 2026) on real documents: the 28 laws and 48 auditing standards above (6,074 articles), 75 questions an auditor might ask, each with three keyword queries written before the answering articles were looked up, and the articles that answer them found by reading. With `cjk_bigram`, the first query finds an answering article in the top 10 for 67 of 75 questions (40 at rank 1), and one of the three queries does for 74; `pdb:jieba` gives 67 and 74 too (34 at rank 1). A whole question typed as a sentence finds nothing, since every word is required. Misses come from wording (函证 in the query, 询证函 in the text; 拒绝 for 不提供), variant characters (帐簿 and 账簿), numbers written two ways (十年 and 10年; `pdb:jieba` also misses 25% against 25％), and names that are not in the text (职务侵占). One person wrote both the questions and the answers; the queries were not written by an agent.
- The read API trusts `X-Remote-User` and `X-Remote-Groups` from a signing-in proxy; there is no sign-in of its own.

Not built: release numbers on publish, the publish endpoint, asset extraction, notifying owners of external links when a provision changes, correcting a confirmed version's dates, an S3 object store, connection pooling.

Next: try `decimal` on real standards and codes (their issuers' sites were not reachable from the environment used so far) and `headings` on real papers; deal with the search misses above (synonyms are data; variant characters and numbers need normalising, which is a code change); questions written by practitioners rather than by the developer, and a scored run with an agent using the full-text tools alone.
