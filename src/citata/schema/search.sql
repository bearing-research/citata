-- Built-in full-text search: one row per provision, its text and heading path cut by the corpus's tokeniser
-- (src/citata/tokenize.py) into a tsvector. The tokeniser runs in the application, the same code for the
-- index and the query, so no text search extension is needed.
--
-- This table is derived data, not content: it can be emptied and rebuilt at any time (`citata reindex`), so it
-- is not append-only. A deployment that uses ParadeDB pg_search instead replaces this file and
-- src/citata/search.py; nothing else touches it.

CREATE TABLE kb.search_doc (
    provision_id bigint PRIMARY KEY REFERENCES kb.provision,
    corpus_key   text NOT NULL REFERENCES kb.corpus,
    tokenizer    text NOT NULL,
    tsv          tsvector NOT NULL,
    indexed_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX search_doc_tsv ON kb.search_doc USING gin (tsv);
CREATE INDEX search_doc_corpus ON kb.search_doc (corpus_key);
