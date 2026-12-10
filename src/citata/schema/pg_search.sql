-- Optional: ParadeDB pg_search (BM25) for corpora whose tokenizer is `pdb:<name>`. Run it only on a server that has
-- the pg_search extension (ParadeDB, AGPL-3.0, or its commercial licence); elsewhere corpora use the tsvector index
-- in search.sql. Written for pg_search 0.25 and later; tested in CI on paradedb/paradedb:0.27.2-pg18.
--
-- Like kb.search_doc this is derived data: one row per provision, rebuilt by `citata reindex`. Only
-- src/citata/search.py reads or writes it.

CREATE EXTENSION IF NOT EXISTS pg_search;

CREATE TABLE kb.search_text (
    provision_id bigint PRIMARY KEY REFERENCES kb.provision,
    corpus_key   text NOT NULL REFERENCES kb.corpus,
    heading_path text NOT NULL,
    body         text NOT NULL,
    normalized   text NOT NULL,                    -- citata.normalize.label of the corpus language when indexed
    indexed_at   timestamptz NOT NULL DEFAULT now()
);

-- One pair of fields (heading_path, body) per tokenizer a corpus may name:
--   pdb:jieba    the unaliased fields. Chinese, in search mode (whole words and their parts: 长江大桥 -> 长江, 大桥,
--                长江大桥), Traditional characters indexed as Simplified.
--   pdb:<name>   fields aliased heading_<name> and body_<name>. Shipped: icu (Unicode word boundaries, most
--                languages) and english (stemming, English stop words).
-- To add a language, add a pair here (for example pdb.simple('stemmer=french', 'stopwords_language=french',
-- 'alias=body_french')) and rebuild the index; `pdb:french` is then accepted with no code change. Every pair makes the
-- index bigger, so a deployment can drop the ones it does not use.
CREATE INDEX search_text_bm25 ON kb.search_text USING paradedb (
    provision_id,
    (heading_path::pdb.jieba('chinese_convert=t2s')),
    (body::pdb.jieba('chinese_convert=t2s')),
    (heading_path::pdb.icu('alias=heading_icu')),
    (body::pdb.icu('alias=body_icu')),
    (heading_path::pdb.simple('stemmer=english', 'stopwords_language=english', 'alias=heading_english')),
    (body::pdb.simple('stemmer=english', 'stopwords_language=english', 'alias=body_english'))
);
CREATE INDEX search_text_corpus ON kb.search_text (corpus_key);
