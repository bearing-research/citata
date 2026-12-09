# citata: notes for coding agents

Read this before changing anything. It records what the owner has decided, what the repository holds, and what has not been shown yet.

## What this is

citata is a knowledge base service for text that is cited precisely: laws, standards, codes, guides, papers. It stores each document as a work with versions, splits every version into addressable provisions, and serves them through tools (fetch by citation, full-text search, version history, related provisions), a read API and a search page.

The design is `docs/design.md`.

This repository is public and the tool is general. Keep it that way: nothing about a particular organisation, its people, its systems or its plans belongs here. A deployment's corpora, sources and settings live with that deployment.

Nothing is built yet beyond the database schema. Nothing has run on real documents.

## Rules

These come from the owner (9 December 2026). Do not relax them.

1. **No working data, ever.** The service holds public documents, an organisation's own reference material, and write-ups that an owning system has already checked and approved for sharing. Case files, client records and anything identifiable stay in the system they belong to. Tests use small texts written for the tests, or public documents.
2. **No secrets** in the repository or in chat. Keys and passwords live in `.env`, which git ignores. Never print them.
3. **No model calls when the service is queried.** Search is fetch by citation and full-text. This is a guide, not a hard rule, and it does not cover loading: the loading pipeline may use a model (OCR on scans, for example). Adding a query-time model call, such as embeddings, is the owner's decision.
4. **Corpora are data, not code.** Nothing in the schema, the tools or the search names a particular corpus. A new body of text is a row in `kb.corpus` and, if its numbering is new, a splitter profile.
5. **One deployment per organisation.** Reuse the code; never put two organisations' content in one database.
6. **Versions and provisions are append-only.** A citation key must resolve to the same words forever. The database enforces this (`schema/01_kb.sql`); do not weaken those triggers.
7. **Infrastructure is PostgreSQL 18 and an object store.** No cloud vendor's proprietary services.
8. **Be exact about what has been shown.** How accurately documents split into provisions has not been measured. Mark unverified claims as unverified.

## Layout

| Path | Contents |
|---|---|
| `docs/design.md` | The design |
| `schema/01_kb.sql` | The content model: corpus, work, version, provision, asset, synonym, relation, external link, access log, with the append-only and confirmation controls |
| `schema/90_selftest.sql` | Self-test of those controls; run it after any schema change |
| `src/citata/` | The package (empty so far) |
| `tests/` | Tests (none so far) |

## Commands

```
createdb citata_selftest
psql -v ON_ERROR_STOP=1 -d citata_selftest -f schema/01_kb.sql -f schema/90_selftest.sql
```

The schema and self-test were run on PostgreSQL 16 only (the one available where they were written). PostgreSQL 18 is the target and has not been tried.

## Conventions

- Python is managed with uv; dependencies in `pyproject.toml`, pinned in `uv.lock` once there are any.
- Plain SQL, no ORM. A control that must hold even if application code is wrong goes in the database, then in `schema/90_selftest.sql`.
- Code comments, docstrings and these notes are in English. What a deployment's users read is in their language and belongs to configuration.

## Not yours to decide

Ask the owner.

- Adding vectors or any query-time model call.
- Who confirms versions (the librarian) in a deployment, and who owns the service.
- Which date a deployment's sessions use as `as_of`.
- Whether a deployment uses ParadeDB `pg_search` (AGPL-3.0) or the fallback. The fallback is PostgreSQL's built-in full-text search with `pg_jieba` or `zhparser`; keep search behind one interface so the switch stays small.

## Where the work stands

Next, in the order of the design's plan: splitter profiles (legal numbering, standards, plain headings) with their self-checks, tried on real public documents; the citation parser; full-text search; the four tools, the read API and the search page.
