# citata

A knowledge base service for text that is cited precisely: laws, standards, codes, guides, papers.

Each document is a work with versions. Every version is split into addressable provisions, so a citation such as `CSA1101@2022-01-05#第十八条` resolves to the same words forever. The service offers fetch by citation, full-text search, version history and related provisions, as agent tools (MCP), a read API and a search page. It makes no model calls when queried.

**Status: phase 1 built, tried on texts written for the tests only.** Splitter profiles with their checks, the citation parser, built-in full-text search, the four tools, the read API and the search page exist and pass their tests. Nothing has run on real documents yet, and how accurately real documents split has not been measured.

- Notes for coding agents, including the owner's rules: [`AGENTS.md`](AGENTS.md)
- Schema: [`src/citata/schema/`](src/citata/schema/)

## Try it

Needs [uv](https://docs.astral.sh/uv/) and PostgreSQL 18 (CI runs on 18; 16 also works). Optional: ParadeDB pg_search for BM25 search (`citata init --pg-search`; corpora with tokenizer `pdb:jieba`, `pdb:icu`, `pdb:english`). Without it, corpora use PostgreSQL's own text search (`pg:english`, `pg:french`, ...) or, for Chinese, Japanese and Korean, `cjk_bigram`.

```
uv sync
createdb citata
export CITATA_DSN=dbname=citata
uv run citata init
uv run citata corpus add law --title "Regulations" --language zh --tokenizer cjk_bigram --profile legal_zh
uv run citata check tests/texts/law_v1.txt --profile legal_zh --show
uv run citata load tests/texts/law_v1.txt --corpus law --work DAM --title 示例档案管理办法 \
    --version-date 2024-12-01 --effective-from 2025-01-01
uv run citata confirm DAM 2024-12-01 --by librarian
CITATA_DEV_PERSON=dev uv run citata serve          # search page on http://127.0.0.1:8000, API schema at /openapi.json
uv run citata mcp --person dev --as-of 2025-06-30  # MCP tools on stdio
```

`uv run citata --help` lists every command; each command has its own `--help`.

Each loaded file is kept as it was, by SHA-256, in an object store (a directory, `CITATA_OBJECTS`, one per database). `GET /api/source?ref=DAM@2024-12-01` returns it, and `uv run citata verify` checks every stored file against its hash and against the database (`--remove-orphans` deletes files no version names, once they are an hour old).

## Develop

```
uv run pre-commit install           # lint (ruff, ty, file hygiene) on every commit
uv run pre-commit run --all-files   # checks tracked files only: git add new files first
uv run pytest                       # with Docker: starts a ParadeDB PostgreSQL 18 container and runs everything
CITATA_TEST_DB=server uv run pytest # or use your own server (libpq PG* settings); pg_search tests need ParadeDB
```

## Licence

Apache License 2.0, see [`LICENSE`](LICENSE).
