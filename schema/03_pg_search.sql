-- Optional: ParadeDB pg_search (BM25) for corpora whose tokenizer is 'jieba'. Run it only on a server that has the
-- pg_search extension (ParadeDB, AGPL-3.0, or its commercial licence); without it, corpora use the built-in index
-- in 02_search.sql. Written against ParadeDB's documentation for pg_search 0.25 and later (`USING paradedb`,
-- `pdb.jieba`); tested in CI on paradedb/paradedb:0.27.2-pg18.
--
-- Like kb.search_doc this is derived data: one row per provision, rebuilt by `citata reindex`. Only
-- src/citata/search.py reads or writes it.

CREATE EXTENSION IF NOT EXISTS pg_search;

CREATE TABLE kb.search_text (
    provision_id bigint PRIMARY KEY REFERENCES kb.provision,
    corpus_key   text NOT NULL REFERENCES kb.corpus,
    heading_path text NOT NULL,
    body         text NOT NULL,
    indexed_at   timestamptz NOT NULL DEFAULT now()
);

-- Search mode (the default) indexes whole words and their parts (长江大桥 -> 长江, 大桥, 长江大桥), so a query for
-- part of a compound still matches. Traditional characters are indexed as simplified ones.
CREATE INDEX search_text_bm25 ON kb.search_text USING paradedb (
    provision_id,
    (heading_path::pdb.jieba('chinese_convert=t2s')),
    (body::pdb.jieba('chinese_convert=t2s'))
);
CREATE INDEX search_text_corpus ON kb.search_text (corpus_key);
