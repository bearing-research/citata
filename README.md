# citata

Evidence for agents and people who cite text precisely: laws, standards, codes, guides, papers.

Each document is a work with versions. Every version is split into addressable provisions, so a citation such as `CSA1101@2022-01-05#第十八条` resolves to the same words forever. The service offers fetch by citation, full-text search, version history, related provisions, a list of what it holds and a check of quotations, as agent tools (MCP), a read API and a search page. It makes no model calls when queried.

It is not retrieval for a prompt. An agent searches, reads a provision's whole text, cites it, and checks its quotations before it answers (`check_quotes`: does each citation resolve, does each quotation occur in it, is its version in force on the session's date). Every provision comes with its citation, the citation as a reader writes it (`《中华人民共和国会计法》（2024-06-28）第十条`), the SHA-256 of its text and the version's dates and source, so an answer can show which edition it relied on and where that text came from.

**Status: phase 1 built; the Chinese legal splitter tried on 84 real documents, the Chinese decimal-clause splitter `clauses_zh` on two stock exchange rulebooks, the US-style `sections` splitter on 13 code chapters, the `headings` splitter on 24 papers.** Splitter profiles with their checks, conversion of Word, PDF and HTML files to text, the citation parser, built-in full-text search, the agent tools, the read API and the search page exist and pass their tests. The `legal_zh` profile has split 36 Chinese laws, regulations, judicial interpretations and local regulations (Word files from the national law database) and 48 auditing standards (PDFs) so that every file passes its checks, and the splits were checked against a second source where one exists (see AGENTS.md). The `sections` profile (codified law whose section numbers rise with gaps: 16.04.010, 51-50-0107) has split two chapters of Washington State's building code rules and eleven chapters of a county building code, all public, and English search was measured on them with 25 questions. The `headings` profile has split 24 quantitative finance papers from arXiv (their HTML versions, and their PDFs with fewer headings found), checked against the authors' LaTeX source, and English search was measured on them with 25 questions. The `decimal` profile has not been tried on real documents, and Chinese search has been measured once, on 76 of those documents (28 laws and the 48 standards, 6,074 articles) loaded into a test database, with 75 questions (see AGENTS.md).

- Notes for coding agents, including the owner's rules: [`AGENTS.md`](AGENTS.md)
- Schema: [`src/citata/schema/`](src/citata/schema/)
- Running it in production: [`deploy/README.md`](deploy/README.md)

## Try it

Needs [uv](https://docs.astral.sh/uv/) and PostgreSQL 18 (CI runs on 18; 16 also works). Without an extension, corpora use PostgreSQL's own text search (`pg:english`, `pg:french`, ...) or, for Chinese, Japanese and Korean, `cjk_bigram`. Recommended: [pg_textsearch](https://github.com/timescale/pg_textsearch) (PostgreSQL licence; the image in [`deploy/postgres`](deploy/postgres/Dockerfile) has it) for BM25 ranking (`citata init --bm25`; corpora with tokenizer `bm25:cjk_bigram`, `bm25:english`), which ranks questions typed as sentences much better. Also possible: ParadeDB pg_search (AGPL-3.0; `citata init --pg-search`; `pdb:jieba`, `pdb:icu`, `pdb:english`).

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
CITATA_DEV_PERSON=dev uv run citata serve          # search page on http://127.0.0.1:8000, API schema at /openapi.json,
                                                   # MCP over HTTP at /mcp
uv run citata mcp --person dev --as-of 2025-06-30  # MCP tools on stdio
```

To run it for real, with sign-in through an OpenID Connect provider (people in the browser, agents with tokens on
`/mcp`) and backups: [`deploy/`](deploy/README.md). After updating
citata, `uv run citata upgrade` brings an existing database to the new schema; the servers refuse to start until it
has run.

`uv run citata --help` lists every command; each command has its own `--help`.

Word, PDF and HTML files are converted to text first, and a person proofreads the text before it is loaded. Conversion needs the `convert` extra (`pip install 'citata[convert]'`; `uv sync` installs it for development):

```
uv run citata convert 某某法.docx              # writes 某某法.txt, one paragraph per line
uv run citata check 某某法.txt --profile legal_zh
uv run citata convert chapter.html --root mainContent   # HTML: read only the element with this id (or tag)
uv run citata check chapter.txt --profile sections
uv run citata convert 2506.03344v1.html --root article --headings   # writes Markdown: # marks by outline level
uv run citata check 2506.03344v1.md --profile headings
```

With `--headings` (HTML and PDF), headings are marked with Markdown's `#` for the `headings` profile. In HTML the levels come from the page's `<section>` elements where it has them (as arXiv's HTML papers, made by LaTeXML, do), else from the heading tags; formulas are written as their TeX between `\(` and `\)`, and LaTeXML's footnotes go on a line of their own after their paragraph. A PDF has no headings, only lines in other sizes and fonts: numbered headings (3, 3.2.1, A.1) set apart from the text, and unnumbered ones set like the first level (Abstract, References), are found; unnumbered lower headings stay in the text. Prefer the HTML version of a paper where there is one.

Search requires every word of the query, or a synonym of it; when no provision has every word it tries again with synonyms inside Chinese compound words (a listed 保存 inside 保存期限 also searched as 保管期限), and when that finds nothing too it returns those with any of the words, best first, and says so (`match_mode` is `any`). A document's title, short title or citation key among the words names that document: its provisions that match the other words come first (`match` is `title`). Synonyms are the corpus's own data, added one pair at a time or from a list, one group of equivalent terms per line, separated by tabs:

```
uv run citata synonym law 函证 询证函 --by librarian
uv run citata synonyms law synonyms.tsv --by librarian
```

Some provisions are known by a name their text does not contain: a criminal code's articles by the crime names the courts give them (职务侵占罪 for 刑法 第二百七十一条). A list of such names, one a line with the work's citation key, the provision's path, the name and where the name comes from, separated by tabs, makes a search that holds a name (or a word that is at least half of one) return the provision first (`match` is `name`), and `read_provision` shows the provision's names. A name is kept by work and path, as courts name articles by number, so it stays with that number in later versions; for a work whose amendments renumber articles, give each version's numbers. Names in Chinese, Japanese or Korean match anywhere in the query; others only as whole words, in any letter case:

```
uv run citata names crime-names.tsv --by librarian
```

For a Chinese corpus the indexed text and every query word are normalised the same way first: full-width forms (２５％ is 25%), variant characters (帐簿 is 账簿) and numbers written in Chinese numerals where they count something (十年 is 10年, 第十条 is 第10条, 百分之二十五 is 25%). The stored text is not changed. After upgrading from a version without this, run `citata reindex`.

Prefer the Word file where an issuer publishes both: a PDF has no paragraphs, only positioned lines, and conversion rebuilds them from the layout. A scanned PDF has no text layer and needs OCR first.

To see what a knowledge base holds, open the browsing pages at `/browse` (off unless `CITATA_BROWSE_GROUP` names who may use them, `all` for everyone signed in): corpora, works and their versions (drafts included), each version's outline and provisions, its original file cut into segments by its profile (and whether a fresh split still gives what was stored), how the articles of two versions pair up with the differences in wording, the links made on each provision, what the search index holds for it, and a search taken apart (how each word is cut, the SQL, the ranks, and for one provision which words do not match it). They are read only, every view is logged, and they are in English.

```
CITATA_DEV_PERSON=dev CITATA_BROWSE_GROUP=all uv run citata serve   # then http://127.0.0.1:8000/browse
```

Each loaded file is kept as it was, by SHA-256, in an object store (a directory, `CITATA_OBJECTS`, one per database). `GET /api/source?ref=DAM@2024-12-01` returns it, and `uv run citata verify` checks every stored file against its hash and against the database (`--remove-orphans` deletes files no version names, once they are an hour old).

### Where a text came from: the ingestion ledger

With `CITATA_LEDGER` set to a directory, every load is recorded first in an ingestion ledger ([vestigo](https://github.com/bearing-research/vestigo), from its main branch, so install citata from the lock (`uv sync`, or `uv export` then `pip install -r`): a wheel alone would take vestigo's last release; its records in the same database, schema `ledger`, made by `citata init`), and each version names its record (`ledger_ref`):

```
export CITATA_LEDGER=ledger CITATA_PERSON=alice
uv run citata init                                                 # also the ledger's schema and its guards
uv run citata fetch https://example.org/law.html                   # writes law.html; prints its record, fetch.…@v=1
uv run citata convert law.html                                     # writes law.txt; correct it by hand if needed
uv run citata load law.txt --from fetch.…@v=1 --note "typo in art. 3" --corpus law --work X --title … --version-date …
uv run citata trace X@2024-12-01 --diff                            # URL, conversion, hand edit (as a diff), who, when
uv run citata verify --ledger                                      # each version's record: present, same bytes, pinned
```

The load converts the original again and records the result; where the text loaded differs from it, the difference is recorded as a hand edit by the person loading, with the note. A text built by a script names it (`--built-with SCRIPT --from INPUT ...`). `--from` also takes a file: one with the bytes of a recorded fetch is that fetch, any other is recorded as supplied by the person. The ledger's versions cannot be rewritten, and a loaded one cannot be deleted, even by plain SQL (vestigo's guards).

## Develop

```
uv run pre-commit install           # lint (ruff, ty, file hygiene) on every commit
uv run pre-commit run --all-files   # checks tracked files only: git add new files first
uv run pytest                       # with Docker: builds deploy/postgres (PostgreSQL 18 with pg_textsearch), runs it
CITATA_TEST_DB=server uv run pytest # or use your own server (libpq PG* settings); pg_search tests need ParadeDB
CITATA_TEST_IMAGE=paradedb/paradedb:0.27.2-pg18 uv run pytest  # the pg_search tests instead of the bm25 ones
```

`trial/` holds a small web app for testers to try a knowledge base, with a model answering through the MCP tools
(development and testing only; `uv sync --all-packages`, then see `trial/README.md`).

## Licence

Apache License 2.0, see [`LICENSE`](LICENSE).
