-- Optional: BM25 ranking with pg_textsearch (Tiger Data, PostgreSQL licence) for corpora whose tokenizer is
-- `bm25:<name>`. Run it only on a server that has the extension and loads it at start
-- (shared_preload_libraries = 'pg_textsearch'): the image in deploy/postgres. Written for pg_textsearch 1.6.
--
-- A bm25:<name> corpus is found as cjk_bigram (name cjk_bigram) or pg:<name> finds it, through kb.search_doc in
-- search.sql; this table holds a copy of each provision's text that pg_textsearch ranks: for cjk_bigram the bigrams
-- (and words) joined by spaces, indexed with the `simple` configuration so each is one token; for a configuration,
-- the heading path and body indexed with that configuration. Like kb.search_doc it is derived data, rebuilt by
-- `citata reindex`. Only src/citata/search.py reads or writes it.

CREATE EXTENSION IF NOT EXISTS pg_textsearch;

CREATE TABLE kb.search_bm25 (
    provision_id bigint PRIMARY KEY REFERENCES kb.search_doc ON DELETE CASCADE,
    corpus_key   text NOT NULL REFERENCES kb.corpus,
    tokenizer    text NOT NULL,
    body         text NOT NULL,
    indexed_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX search_bm25_corpus ON kb.search_bm25 (corpus_key);

-- One partial index per tokenizer a corpus may name, called search_bm25_<name>, holding only that tokenizer's rows
-- (so each has its own statistics):
--   bm25:cjk_bigram   Chinese, Japanese and Korean, from citata's own bigrams; needs no dictionary or parser.
--   bm25:english      English, stemmed, without stop words.
-- To add a language, add an index here for a text search configuration the server has (for example
-- `search_bm25_french ... WITH (text_config = 'french') WHERE tokenizer = 'bm25:french'`); `bm25:french` is then
-- accepted with no code change. The name must be the configuration's, which also makes the tsvector that finds
-- the provisions. A configuration outside pg_catalog is named with its schema in text_config ('public.jieba'),
-- since PostgreSQL builds an index with a search path of pg_catalog alone.
CREATE INDEX search_bm25_cjk_bigram ON kb.search_bm25 USING bm25 (body)
    WITH (text_config = 'simple') WHERE tokenizer = 'bm25:cjk_bigram';
CREATE INDEX search_bm25_english ON kb.search_bm25 USING bm25 (body)
    WITH (text_config = 'english') WHERE tokenizer = 'bm25:english';

-- Chinese word splitters, where the server has them (the image in deploy/postgres has both; elsewhere this does
-- nothing): each gives a text search configuration, so pg:<name> and bm25:<name> corpora can use it. Both cut by
-- dictionary, so Chinese text for them is normalised as for a dictionary tokenizer (citata.normalize).
--   bm25:zhparser   zhparser (SCWS); every part of speech kept as a word except punctuation, so phrases hold.
--   bm25:jieba      pg_jieba (cppjieba), a copy of its jiebacfg configuration (its mixed segmentation).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'zhparser') THEN
        CREATE EXTENSION IF NOT EXISTS zhparser;
        IF NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgname = 'zhparser' AND cfgnamespace = 'public'::regnamespace) THEN
            CREATE TEXT SEARCH CONFIGURATION public.zhparser (PARSER = zhparser);
            ALTER TEXT SEARCH CONFIGURATION public.zhparser
                ADD MAPPING FOR a, b, c, d, e, f, g, h, i, j, k, l, m, n, o, p, q, r, s, t, u, v, x, y, z WITH simple;
        END IF;
        CREATE INDEX search_bm25_zhparser ON kb.search_bm25 USING bm25 (body)
            WITH (text_config = 'public.zhparser') WHERE tokenizer = 'bm25:zhparser';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_jieba') THEN
        CREATE EXTENSION IF NOT EXISTS pg_jieba;
        IF NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgname = 'jieba' AND cfgnamespace = 'public'::regnamespace) THEN
            CREATE TEXT SEARCH CONFIGURATION public.jieba (COPY = jiebacfg);
        END IF;
        CREATE INDEX search_bm25_jieba ON kb.search_bm25 USING bm25 (body)
            WITH (text_config = 'public.jieba') WHERE tokenizer = 'bm25:jieba';
    END IF;
END
$$;
