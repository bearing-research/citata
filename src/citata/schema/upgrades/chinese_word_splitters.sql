-- The Chinese word splitters in bm25.sql (zhparser, pg_jieba): their configurations and BM25 indexes, for a
-- database whose kb.search_bm25 was made before them. Nothing where the database has no kb.search_bm25 or the
-- server has neither extension. Kept the same as the block at the end of bm25.sql.
DO $$
BEGIN
    IF to_regclass('kb.search_bm25') IS NULL THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'zhparser') THEN
        CREATE EXTENSION IF NOT EXISTS zhparser;
        IF NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgname = 'zhparser' AND cfgnamespace = 'public'::regnamespace) THEN
            CREATE TEXT SEARCH CONFIGURATION public.zhparser (PARSER = zhparser);
            ALTER TEXT SEARCH CONFIGURATION public.zhparser
                ADD MAPPING FOR a, b, c, d, e, f, g, h, i, j, k, l, m, n, o, p, q, r, s, t, u, v, x, y, z WITH simple;
        END IF;
        CREATE INDEX IF NOT EXISTS search_bm25_zhparser ON kb.search_bm25 USING bm25 (body)
            WITH (text_config = 'public.zhparser') WHERE tokenizer = 'bm25:zhparser';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_jieba') THEN
        CREATE EXTENSION IF NOT EXISTS pg_jieba;
        IF NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgname = 'jieba' AND cfgnamespace = 'public'::regnamespace) THEN
            CREATE TEXT SEARCH CONFIGURATION public.jieba (COPY = jiebacfg);
        END IF;
        CREATE INDEX IF NOT EXISTS search_bm25_jieba ON kb.search_bm25 USING bm25 (body)
            WITH (text_config = 'public.jieba') WHERE tokenizer = 'bm25:jieba';
    END IF;
END
$$;
