-- Built-in full-text search: one row per provision of a corpus whose tokenizer is `pg:<config>`, `cjk_bigram` or
-- `bm25:<name>`, its text and heading path as a tsvector (for bm25:<name>, made as cjk_bigram or pg:<name> makes it;
-- the optional bm25.sql ranks those by BM25). For `pg:<config>` PostgreSQL makes the tsvector with that text search
-- configuration (to_tsvector); for `cjk_bigram` the application cuts the text (src/citata/tokenize.py), the same
-- code for the index and the query, so no text search extension is needed. Corpora whose tokenizer is
-- `pdb:<name>` are indexed by ParadeDB pg_search instead, in the optional pg_search.sql, which runs after this
-- file and does not replace it. src/citata/search.py is the only module that reads or writes either.
--
-- This table is derived data, not content: it can be emptied and rebuilt at any time (`citata reindex`), so it
-- is not append-only.

CREATE TABLE kb.search_doc (
    provision_id bigint PRIMARY KEY REFERENCES kb.provision,
    corpus_key   text NOT NULL REFERENCES kb.corpus,
    tokenizer    text NOT NULL,
    tsv          tsvector NOT NULL,
    normalized   text NOT NULL,                    -- citata.normalize.label of the corpus language when indexed
    indexed_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX search_doc_tsv ON kb.search_doc USING gin (tsv);
CREATE INDEX search_doc_corpus ON kb.search_doc (corpus_key);
