# citata

A knowledge base service for text that is cited precisely: laws, standards, codes, guides, papers.

Each document is a work with versions. Every version is split into addressable provisions, so a citation such as `CSA1101@2022-01-05#第十八条` resolves to the same words forever. The service offers fetch by citation, full-text search, version history and related provisions, as agent tools (MCP), a read API and a search page. It makes no model calls when queried.

**Status: design and database schema only.** Nothing else is built, and nothing has run on real documents.

- Design: [`docs/design.md`](docs/design.md)
- Notes for coding agents, including the owner's rules: [`AGENTS.md`](AGENTS.md)
- Schema: [`schema/01_kb.sql`](schema/01_kb.sql), self-test in [`schema/90_selftest.sql`](schema/90_selftest.sql)

## Try the schema

```
createdb citata_selftest
psql -v ON_ERROR_STOP=1 -d citata_selftest -f schema/01_kb.sql -f schema/90_selftest.sql
```

Run on PostgreSQL 16 so far; PostgreSQL 18 is the target.

## Licence

Apache License 2.0, see [`LICENSE`](LICENSE).
