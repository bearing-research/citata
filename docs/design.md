# citata: design

Status, 10 December 2026: phase 1 is built (splitters, citation parser, built-in full-text search, the four tools, read API, search page) and tested on short texts written for the tests. Nothing has run on real documents. Statements below that have not been tried are marked as such.

## Summary

citata is a knowledge base service for text that people and agents must cite exactly: laws, regulations, professional standards, building codes, engineering guides, papers.

- **A provision is the unit.** Each document is a work with versions, and each version is split into addressable provisions (an article, a paragraph, a numbered clause, a section). Every search result and every citation points at one provision in one version.
- **Citations resolve forever.** Versions and provisions are append-only, so a key such as `CSA1101@2022-01-05#第十八条` returns the same words years later.
- **Point-in-time answers.** A query carries a date, and the service answers with the text in force on that date.
- **A tool server with no model inside.** Fetch by citation, full-text search, version history and related provisions are offered as MCP tools, a read API and a search page. The service calls no model when it is queried. The agent that uses the tools does the semantic work: it rewords queries, follows links between provisions and reads what it fetches.
- **Corpora are configuration.** Nothing in the schema or the tools names a particular body of text. One code base serves different organisations with different content, one deployment each.

It runs on PostgreSQL and an object store, and nothing else.

## What it holds, and what it does not

It holds published text and an organisation's own reference material: legislation, standards and their guidance, codes, manuals, papers, and write-ups that another system has already reviewed and approved for sharing.

It does not hold working data. Case files, client records and anything that needs a per-document permission stay in the system they belong to. It is also not where conclusions are made: an agent reads it to explain and to cite, and people decide.

## Content model

The model borrows the split between a work and its versions from [Akoma Ntoso](https://docs.oasis-open.org/legaldocml/akn-core/v1.0/akn-core-v1.0-part1-vocabulary.html), the OASIS standard for legal documents. It takes the idea, not the XML: tables in PostgreSQL (`schema/01_kb.sql`).

| Table | One row per | Key fields |
| --- | --- | --- |
| `kb.corpus` | Body of documents under one set of rules | key, title, language and tokeniser, splitter profile, read rule (who may search it), whether a version needs a named person's confirmation, whether versions carry effective dates |
| `kb.work` | Document, independent of amendments | corpus, issuer, document type, official number, short citation key, other attributes set by the corpus (for a paper: authors, year, DOI) |
| `kb.version` | Text of a work as issued or amended | promulgated on, effective from, effective to (null means in force), why it ended (amended or repealed), the version it replaces, source URL, source file hash, retrieved at, confirmed by and when |
| `kb.provision` | Article, paragraph or item in one version | stable path (`第十条/第二款`, `5.3.2`), heading path, number, text, hash of the text, other attributes set by the corpus (for a building code: mandatory clause, commentary) |
| `kb.asset` | Table, figure or formula that belongs to a provision | kind, caption, table content as structured text, image file in the object store by hash. Returned with its provision |
| `kb.synonym` | Pair of terms that should match each other | corpus, term, equivalent, added by. Kept by the librarian; widens full-text search without a model |
| `kb.relation` | Link between works or provisions | kind (amends, repeals, interprets, implements, cites), source and target |
| `kb.external_link` | Link from an object in another system to a provision | system, object kind and id, provision. For example a validation rule that rests on a clause |
| `kb.access_log` | Search or provision opened | when, who, session, what |

**Corpora are data.** Adding a body of text is a row in `kb.corpus` and, if its numbering is new, a splitter profile. It needs no schema change.

**Stable citation keys.** A reference reads `work key @ version date # provision path`. A provision that does not change between versions keeps its path, so "the same text in the next version" is a hash comparison. Guidance that interprets a standard is its own work, linked by an `interprets` relation.

**Two dates, not one.** Each version carries when it took effect and when this knowledge base took it as fact (`confirmed_at`). A point-in-time query asks for the text in force on a date. An audit-trail query also asks what the knowledge base knew on that date. Correcting the dates of a confirmed version, with the earlier values kept, is designed but not built.

**Which date a query uses.** The service answers for any date it is given. Choosing the date belongs to the caller: the launcher of an agent session fixes one `as_of` for the session, and no tool takes a date from the agent.

**Status is a fact with a source.** Effective dates and repeal status are read from the document's own text and from the issuer's list. A parser proposes them, and in a corpus that requires it a named person confirms each version before it becomes visible. The database refuses two confirmed versions of one work in force on the same day. Agents only read; they have no tool that writes.

## Access and confidentiality

**Access is per corpus.** Each corpus carries one read rule: everyone signed in, or a named group. There is no per-document permission, so material that needs one does not belong here.

**Queries can be sensitive even when the content is public.** A question asked while working on a case can identify that case. The service sends a query nowhere: search is full-text inside its own database, with no embedding or reranking call. For the same reason the access log is treated as sensitive, and it is append-only.

**One way in from another system.** A publish endpoint lets an owning system add a document to a corpus that allows it, after that system's own checks and approval, for example a reviewed and de-identified case study. Everything else enters through the loading pipeline. The service never calls another system.

**Returned text is data.** Text handed to an agent is marked as file content, not instructions. Public documents can be edited upstream by anyone, so this applies to public corpora too.

## Loading pipeline

A source list decides what is fetched. A model never chooses.

1. **Fetch and register.** Store the original file by hash in the object store; record URL, retrieval time and hash. Never overwrite.
2. **Detect change.** A new hash on a known URL, or a new item on an issuer's list, opens a review task. It does not change the knowledge base by itself.
3. **Extract text.** Word and HTML originals are preferred where the issuer publishes them. PDFs with a text layer are read directly (`pdfplumber`), with [Docling](https://github.com/docling-project/docling) for Office files and for layouts where page numbers and headers must be removed. A scan needs a document-parsing model, run as a separate offline step and proofread. That is allowed: the rule against model calls covers queries, not loading.
4. **Split into provisions.** Rule-based splitters, one profile per kind of document, chosen by the corpus: Chinese legal numbering (编, 章, 节, 条, 款, 项), numbered standards and their guidance, question-and-answer documents, decimal clause numbers, and plain headings for documents with no numbering scheme. Each file is checked before it can go live: numbers run without gaps or repeats, and the pieces joined back reproduce the source text exactly. A file that fails goes to a person. **Accuracy has not been measured.**
5. **Diff against the previous version.** Provision hashes show what changed. Outside objects whose `kb.external_link` points at a changed or repealed provision are listed for their owners.
6. **Confirm.** In a corpus that requires it, a named librarian confirms the work, the version, its effective dates and its status.
7. **Index.** One row per provision with its heading path, covered by the full-text index with the corpus's tokeniser. No embedding step.
8. **Publish.** Make the version live and record a content release number, so a citation can say which release it was read from.

## Retrieval

Every tool is deterministic: exact references are looked up, and search is filtered full-text.

**How a search runs**

1. **Exact reference first.** If the query names a citation, a parser resolves it to the provision. No ranking.
2. **Filter.** Corpus, issuer, document type, status and `as_of` (effective from ≤ date < effective to) are conditions of the query, not a step after it.
3. **Full-text search.** BM25 over provision text plus heading path, with the corpus's tokeniser. The synonym table widens matches.
4. **Annotate.** Each hit carries its citation key, status, effective range, and a flag when a newer version exists.
5. **The agent iterates.** It rewords and searches again, moves between a provision and what interprets it, and reads neighbours. Results are capped in size and say when they were cut.

**Tools**

| Tool | Arguments | Returns |
| --- | --- | --- |
| `kb_search` | `query`, `corpus?`, `filters?`, `limit` | Hits with citation key, heading path, snippet, status, effective range |
| `kb_get` | `ref`, `context?` (neighbouring provisions) | Full provision text with its tables and figures, version details, "superseded by" if any |
| `kb_versions` | `work` | Every version with dates and status, and which provisions changed |
| `kb_related` | `ref` | Interprets and interpreted by, amends, cites, and outside objects that rest on it |

**Session.** The launcher gives the server the session id, the acting person and `as_of`, fixed for the session. The list of corpora in the tools' descriptions is generated from the corpus table at start-up, limited to what the caller may read.

**People.** The search page uses the same functions, so people and agents see the same results. Someone who wants to ask in plain language points an agent at the MCP server; the service has no chat feature.

**Checking a citation.** Another system can check a quoted provision through the read API: the reference resolves, the quote occurs in the provision, and the version was in force on a given date. That is a lookup, not a model call.

**Measuring it, and when to add vectors.** The plan is an answer key: people who know the corpus write about 200 real questions with the provisions that answer them, and an agent is scored using the full-text tools alone. Vector search is added only if misses cluster on wording that synonyms cannot cover. It would put a model call inside the service at query time, so it is a decision for the owner of a deployment, not a default. **No such test has been run.**

## Parts used

Checked 9 December 2026.

| Need | Choice | Licence | Note |
| --- | --- | --- | --- |
| Storage | PostgreSQL 18 | PostgreSQL licence | The schema has been run on PostgreSQL 16 only so far |
| Chinese full-text search | [ParadeDB pg\_search](https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/jieba) with the jieba tokeniser | [AGPL-3.0](https://paradedb.com/blog/agpl), commercial licence available | BM25 ranking inside PostgreSQL. Read its terms before deploying. Fallback: built-in full-text search with `pg_jieba` or `zhparser` (weaker ranking, permissive licences). Search sits behind one interface so the switch stays small. Not integrated yet |
| Tool server | [MCP Python SDK](https://pypi.org/project/mcp) 2.x | MIT | Python 3.10+. Stdio transport |
| Read API and search page | Starlette, served by uvicorn | BSD-3-Clause | No scripts from a CDN |
| Office files and difficult PDF layouts | [Docling](https://github.com/docling-project/docling) | MIT | Used at load time only |
| Scans | A document-parsing model such as PaddleOCR-VL | Apache-2.0 | Offline, at load time, proofread. Needs a GPU |
| Vector search, deferred | pgvector | PostgreSQL licence | Only if the answer key shows full-text misses |

**Why not a retrieval platform.** Platforms such as RAGFlow, Onyx and Dify embed documents and generate answers inside the platform, which means model calls at query time, and they treat a document's versions and effective dates as metadata at best. Here those are columns and constraints, because point-in-time answers and stable citations depend on them.

## Deployments

| Part | General | Set per deployment |
| --- | --- | --- |
| Storage | Corpus, work, version, provision, asset, relation, synonym, external link | The corpora, their issuers and document types |
| Splitting | Splitter profiles and their self-checks | Which profile each corpus uses; a new profile if the numbering is new |
| Search | Citation lookup, filters, full-text, synonyms | Tokeniser per corpus, the synonym list |
| Access | One read rule per corpus | Who is in each group, and how people sign in |
| Dates | Effective ranges, `as_of`, confirmation | Whether a corpus has effective dates and needs confirmation |
| Publishing from another system | The publish endpoint | Which corpora accept it, and from which system |

One deployment per organisation. Two organisations' content never share a database.

How well the model fits depends on the text. Regulations, standards and codes fit closely: numbered clauses, editions and amendments, effective dates, exact citation. Papers and reference books fit more loosely: sections instead of clauses, no effective dates, and questions tend to be about ideas, not wording, so they are the likelier case for vectors. Tables, figures and formulas are kept as assets of their provision; extracting them well from PDFs has not been tried.

## Plan

1. **Core.** Splitter profiles for legal numbering, numbered standards and plain headings, with their self-checks, tried on real public documents; the citation parser; full-text search; the four tools, the read API and the search page.
2. **Measurement.** The answer key and a scored run with an agent.
3. **Publishing.** The publish endpoint and withdrawal.
4. **More profiles and assets,** as deployments need them.

## Not yet shown

- How accurately documents split into provisions.
- How good full-text search is without vectors, for any corpus.
- The schema and the code on PostgreSQL 18 (run on 16 only).
- ParadeDB pg_search. What is built is the fallback: tokens made in Python (CJK bigrams, or words for languages written with spaces) stored as a tsvector in `kb.search_doc`, phrase queries, ranking by `ts_rank_cd`.
- Table, figure and formula extraction.
