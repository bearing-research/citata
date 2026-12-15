-- Self-test of the controls in kb.sql. Run on a database that holds only the schema:
--   psql -v ON_ERROR_STOP=1 -d <db> -f src/citata/schema/kb.sql -f src/citata/schema/upgrades.sql \
--        -f src/citata/schema/search.sql \
--        -f src/citata/schema/selftest.sql
-- Everything happens in one transaction that is rolled back. The texts are invented for the test.

BEGIN;

CREATE FUNCTION pg_temp.must_fail(what text, stmt text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        EXECUTE stmt;
    EXCEPTION WHEN OTHERS THEN
        RAISE NOTICE 'ok, refused: % (%)', what, SQLERRM;
        RETURN;
    END;
    RAISE EXCEPTION 'SELF-TEST FAILED, not refused: %', what;
END $$;

-- Refused by one of citata's own controls (restrict_violation), not by some other error.
CREATE FUNCTION pg_temp.must_refuse(what text, stmt text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        EXECUTE stmt;
    EXCEPTION WHEN restrict_violation THEN
        RAISE NOTICE 'ok, refused: % (%)', what, SQLERRM;
        RETURN;
    END;
    RAISE EXCEPTION 'SELF-TEST FAILED, not refused: %', what;
END $$;

CREATE FUNCTION pg_temp.must_be(what text, got bigint, want bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF got IS DISTINCT FROM want THEN
        RAISE EXCEPTION 'SELF-TEST FAILED: % (got %, want %)', what, got, want;
    END IF;
    RAISE NOTICE 'ok: %', what;
END $$;

INSERT INTO kb.corpus (corpus_key, title, language, tokenizer, splitter_profile, read_rule)
VALUES ('law', 'Test laws', 'zh', 'jieba', 'legal_zh', 'all');
INSERT INTO kb.corpus (corpus_key, title, language, tokenizer, splitter_profile, read_rule, needs_confirmation, has_effective_dates)
VALUES ('paper', 'Test papers', 'en', 'default', 'sections', 'all', false, false);

INSERT INTO kb.work (corpus_key, cite_key, title) VALUES ('law', 'TESTLAW', '测试法');
INSERT INTO kb.work (corpus_key, cite_key, title) VALUES ('paper', 'TESTPAPER', 'A test paper');

SELECT pg_temp.must_fail('a read rule naming two groups',
    $$INSERT INTO kb.corpus (corpus_key, title, language, tokenizer, splitter_profile, read_rule)
      VALUES ('two', 'x', 'zh', 'jieba', 'legal_zh', 'legal,staff')$$);

SELECT pg_temp.must_fail('a provision name with a space at the end',
    $$INSERT INTO kb.provision_name (work_id, path, name, source, added_by)
      SELECT work_id, '第一条', '测试罪 ', '测试', 'x' FROM kb.work WHERE cite_key = 'TESTLAW'$$);
SELECT pg_temp.must_fail('a provision name without a source',
    $$INSERT INTO kb.provision_name (work_id, path, name, source, added_by)
      SELECT work_id, '第一条', '测试罪', '', 'x' FROM kb.work WHERE cite_key = 'TESTLAW'$$);

SELECT pg_temp.must_fail('a cite key with @',
    $$INSERT INTO kb.work (corpus_key, cite_key, title) VALUES ('law', 'BAD@KEY', 'x')$$);

-- Version 1 of the law, with two provisions.
INSERT INTO kb.version (work_id, title, version_date, source_hash, source_type, retrieved_at)
SELECT work_id, title, DATE '2020-01-01', repeat('a', 64), 'text/plain', now() FROM kb.work WHERE cite_key = 'TESTLAW';

INSERT INTO kb.provision (version_id, path, ordinal, body, body_hash, wording_hash)
SELECT version_id, '第一条', 1, '为了测试，制定本法。', repeat('1', 64), repeat('1', 64) FROM kb.version WHERE version_date = DATE '2020-01-01';
INSERT INTO kb.provision (version_id, path, ordinal, body, body_hash, wording_hash)
SELECT version_id, '第二条', 2, '本法自2020年3月1日起施行。', repeat('2', 64), repeat('2', 64) FROM kb.version WHERE version_date = DATE '2020-01-01';

SELECT pg_temp.must_be('an unconfirmed version is not visible',
    (SELECT count(*) FROM kb.provisions_on(DATE '2021-06-30')), 0);

SELECT pg_temp.must_fail('confirming without an effective date',
    $$UPDATE kb.version SET confirmed_by = 'librarian', confirmed_at = now() WHERE version_date = DATE '2020-01-01'$$);

UPDATE kb.version SET effective_from = DATE '2020-03-01', confirmed_by = 'librarian', confirmed_at = now()
 WHERE version_date = DATE '2020-01-01';

SELECT pg_temp.must_be('the confirmed version is visible on a day it is in force',
    (SELECT count(*) FROM kb.provisions_on(DATE '2021-06-30')), 2);
SELECT pg_temp.must_be('and not before it takes effect',
    (SELECT count(*) FROM kb.provisions_on(DATE '2020-02-01')), 0);
SELECT pg_temp.must_be('the citation key reads work@date#path',
    (SELECT count(*) FROM kb.provisions_on(DATE '2021-06-30') WHERE citation = 'TESTLAW@2020-01-01#第一条'), 1);

SELECT pg_temp.must_fail('changing a provision',
    $$UPDATE kb.provision SET body = 'changed' WHERE path = '第一条'$$);
SELECT pg_temp.must_fail('deleting a provision',
    $$DELETE FROM kb.provision WHERE path = '第一条'$$);
SELECT pg_temp.must_fail('adding a provision to a confirmed version',
    $$INSERT INTO kb.provision (version_id, path, ordinal, body, body_hash, wording_hash)
      SELECT version_id, '第三条', 3, 'x', repeat('3', 64), repeat('3', 64) FROM kb.version WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_fail('adding an asset to a confirmed version',
    $$INSERT INTO kb.asset (provision_id, kind, ordinal, content)
      SELECT provision_id, 'table', 1, 'x' FROM kb.provision WHERE path = '第一条'$$);
SELECT pg_temp.must_fail('changing a confirmed version''s effective date',
    $$UPDATE kb.version SET effective_from = DATE '2020-04-01' WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_fail('changing a version''s source hash',
    $$UPDATE kb.version SET source_hash = repeat('b', 64) WHERE version_date = DATE '2020-01-01'$$);
-- The ledger record may be filled once where it was missing, never changed; who loaded it never changes.
UPDATE kb.version SET ledger_ref = 'text.abc@v=1' WHERE version_date = DATE '2020-01-01';
SELECT pg_temp.must_refuse('changing a version''s ledger record',
    $$UPDATE kb.version SET ledger_ref = 'text.abc@v=2' WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_refuse('removing a version''s ledger record',
    $$UPDATE kb.version SET ledger_ref = NULL WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_refuse('changing who loaded a version',
    $$UPDATE kb.version SET loaded_by = 'someone else' WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_fail('a ledger record that is not id@v=N',
    $$INSERT INTO kb.version (work_id, title, version_date, source_hash, source_type, retrieved_at, ledger_ref)
      SELECT work_id, 't', DATE '1999-01-01', repeat('a', 64), 'text/plain', now(), 'a/b@v=1' FROM kb.work LIMIT 1$$);
SELECT pg_temp.must_fail('changing a version''s source media type',
    $$UPDATE kb.version SET source_type = 'text/markdown' WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_fail('unconfirming a version',
    $$UPDATE kb.version SET confirmed_by = NULL, confirmed_at = NULL WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_fail('deleting a version',
    $$DELETE FROM kb.version WHERE version_date = DATE '2020-01-01'$$);

-- Version 2 amends the law. It cannot be confirmed while version 1 is still open-ended.
INSERT INTO kb.version (work_id, title, version_date, effective_from, source_hash, source_type, retrieved_at,
                        replaces_version_id)
SELECT w.work_id, w.title, DATE '2024-01-01', DATE '2024-07-01', repeat('c', 64), 'text/plain', now(), v.version_id
  FROM kb.work w JOIN kb.version v USING (work_id) WHERE w.cite_key = 'TESTLAW';
INSERT INTO kb.provision (version_id, path, ordinal, body, body_hash, wording_hash)
SELECT version_id, '第一条', 1, '为了更好地测试，制定本法。', repeat('4', 64), repeat('4', 64) FROM kb.version WHERE version_date = DATE '2024-01-01';

SELECT pg_temp.must_fail('two confirmed versions in force on the same day',
    $$UPDATE kb.version SET confirmed_by = 'librarian', confirmed_at = now() WHERE version_date = DATE '2024-01-01';
      SET CONSTRAINTS kb.version_no_overlap IMMEDIATE$$);
SET CONSTRAINTS kb.version_no_overlap DEFERRED;

-- The right way: end the old version and confirm the new one together, in either order.
UPDATE kb.version SET confirmed_by = 'librarian', confirmed_at = now() WHERE version_date = DATE '2024-01-01';
UPDATE kb.version SET effective_to = DATE '2024-07-01', end_reason = 'amended' WHERE version_date = DATE '2020-01-01';
SET CONSTRAINTS kb.version_no_overlap IMMEDIATE;
SET CONSTRAINTS kb.version_no_overlap DEFERRED;

SELECT pg_temp.must_be('the day before the amendment shows the old text',
    (SELECT count(*) FROM kb.provisions_on(DATE '2024-06-30') WHERE citation = 'TESTLAW@2020-01-01#第一条'), 1);
SELECT pg_temp.must_be('the day of the amendment shows the new text only',
    (SELECT count(*) FROM kb.provisions_on(DATE '2024-07-01') WHERE citation LIKE 'TESTLAW@2020%'), 0);
SELECT pg_temp.must_be('and the new text is there',
    (SELECT count(*) FROM kb.provisions_on(DATE '2024-07-01') WHERE citation = 'TESTLAW@2024-01-01#第一条'), 1);
SELECT pg_temp.must_fail('changing a confirmed version''s title',
    $$UPDATE kb.version SET title = 'x' WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_fail('changing a confirmed version''s number',
    $$UPDATE kb.version SET doc_number = 'x' WHERE version_date = DATE '2020-01-01'$$);
SELECT pg_temp.must_fail('recording a version''s end a second time',
    $$UPDATE kb.version SET effective_to = DATE '2025-01-01' WHERE version_date = DATE '2020-01-01'$$);

-- A corpus without confirmation or effective dates: live as soon as it is loaded.
INSERT INTO kb.version (work_id, title, version_date, source_hash, source_type, retrieved_at)
SELECT work_id, title, DATE '2023-05-01', repeat('d', 64), 'text/markdown', now() FROM kb.work WHERE cite_key = 'TESTPAPER';
INSERT INTO kb.provision (version_id, path, ordinal, body, body_hash, wording_hash)
SELECT version_id, '1/p1', 1, 'An invented first paragraph.', repeat('5', 64), repeat('5', 64) FROM kb.version WHERE version_date = DATE '2023-05-01';
SELECT pg_temp.must_be('a paper is visible without confirmation or dates',
    (SELECT count(*) FROM kb.provisions_on(DATE '2024-07-01') WHERE corpus_key = 'paper'), 1);

-- A second version of the paper replaces the first, though nothing ends the first.
INSERT INTO kb.version (work_id, title, version_date, source_hash, source_type, retrieved_at)
SELECT work_id, title, DATE '2024-02-01', repeat('e', 64), 'text/markdown', now() FROM kb.work WHERE cite_key = 'TESTPAPER';
INSERT INTO kb.provision (version_id, path, ordinal, body, body_hash, wording_hash)
SELECT version_id, '1/p1', 1, 'A revised first paragraph.', repeat('6', 64), repeat('6', 64) FROM kb.version WHERE version_date = DATE '2024-02-01';
SELECT pg_temp.must_be('only the latest version of an undated work is current',
    (SELECT count(*) FROM kb.provisions_on(DATE '2024-07-01') WHERE corpus_key = 'paper'), 1);
SELECT pg_temp.must_be('and it is the new one',
    (SELECT count(*) FROM kb.provisions_on(DATE '2024-07-01') WHERE citation = 'TESTPAPER@2024-02-01#1/p1'), 1);
SELECT pg_temp.must_be('an undated work has no "before": the latest version is current on any day',
    (SELECT count(*) FROM kb.provisions_on(DATE '2000-01-01') WHERE citation = 'TESTPAPER@2024-02-01#1/p1'), 1);

-- A dated corpus without confirmation, its versions loaded without a start date: each counts from its version date.
INSERT INTO kb.corpus (corpus_key, title, language, tokenizer, splitter_profile, read_rule, needs_confirmation)
VALUES ('guide', 'Test guides', 'en', 'default', 'sections', 'all', false);
INSERT INTO kb.work (corpus_key, cite_key, title) VALUES ('guide', 'TESTGUIDE', 'A test guide');
INSERT INTO kb.version (work_id, title, version_date, source_hash, source_type, retrieved_at)
SELECT work_id, title, d, repeat(h, 64), 'text/markdown', now()
  FROM kb.work, (VALUES (DATE '2023-05-01', 'f'), (DATE '2024-02-01', '7')) AS x(d, h) WHERE cite_key = 'TESTGUIDE';
INSERT INTO kb.provision (version_id, path, ordinal, body, body_hash, wording_hash)
SELECT version_id, '1/p1', 1, 'Guide text of ' || version_date, md5(version_date::text) || md5(version_date::text),
       md5(version_date::text) || md5(version_date::text)
  FROM kb.version JOIN kb.work USING (work_id) WHERE cite_key = 'TESTGUIDE';
SELECT pg_temp.must_be('a dated version without a start date is not current before its version date',
    (SELECT count(*) FROM kb.provisions_on(DATE '2023-06-01') WHERE citation = 'TESTGUIDE@2023-05-01#1/p1'), 1);
SELECT pg_temp.must_be('and before either was issued, neither is',
    (SELECT count(*) FROM kb.provisions_on(DATE '2023-01-01') WHERE corpus_key = 'guide'), 0);

-- The access log is insert-only.
INSERT INTO kb.access_log (person, action) VALUES ('tester', 'kb_search');
SELECT pg_temp.must_fail('changing the access log', $$UPDATE kb.access_log SET person = 'someone else'$$);
SELECT pg_temp.must_fail('deleting from the access log', $$DELETE FROM kb.access_log$$);

-- TRUNCATE skips row triggers, so it is refused on its own.
SELECT pg_temp.must_refuse('emptying the access log', $$TRUNCATE kb.access_log$$);

INSERT INTO kb.schema_upgrade (name) VALUES ('selftest');
SELECT pg_temp.must_refuse('changing the record of upgrades', $$UPDATE kb.schema_upgrade SET name = 'other'$$);
SELECT pg_temp.must_refuse('deleting the record of upgrades', $$DELETE FROM kb.schema_upgrade$$);
SELECT pg_temp.must_refuse('emptying the record of upgrades', $$TRUNCATE kb.schema_upgrade$$);
SELECT pg_temp.must_refuse('emptying the provisions', $$TRUNCATE kb.provision CASCADE$$);
SELECT pg_temp.must_refuse('emptying the versions', $$TRUNCATE kb.version CASCADE$$);
SELECT pg_temp.must_refuse('emptying the works, and so their versions', $$TRUNCATE kb.work CASCADE$$);
SELECT pg_temp.must_refuse('emptying the assets', $$TRUNCATE kb.asset$$);

-- A work keeps its citation key and corpus; what it was first loaded as may be corrected.
SELECT pg_temp.must_refuse('renaming a citation key', $$UPDATE kb.work SET cite_key = 'OTHER' WHERE cite_key = 'TESTLAW'$$);
SELECT pg_temp.must_refuse('moving a work to another corpus',
    $$UPDATE kb.work SET corpus_key = 'paper' WHERE cite_key = 'TESTLAW'$$);
UPDATE kb.work SET issuer = '测试机关', title = '测试法（更正）' WHERE cite_key = 'TESTLAW';

-- A corpus with works keeps its rules for what is live; one without works may still change.
SELECT pg_temp.must_refuse('turning confirmation off, which would publish drafts',
    $$UPDATE kb.corpus SET needs_confirmation = false WHERE corpus_key = 'law'$$);
SELECT pg_temp.must_refuse('dropping effective dates', $$UPDATE kb.corpus SET has_effective_dates = false WHERE corpus_key = 'law'$$);
SELECT pg_temp.must_refuse('another splitter for stored provisions',
    $$UPDATE kb.corpus SET splitter_profile = 'decimal' WHERE corpus_key = 'law'$$);
UPDATE kb.corpus SET title = 'Test laws (renamed)', read_rule = 'legal', tokenizer = 'cjk_bigram' WHERE corpus_key = 'law';
INSERT INTO kb.corpus (corpus_key, title, language, tokenizer, splitter_profile, read_rule)
VALUES ('empty', 'No works yet', 'zh', 'cjk_bigram', 'legal_zh', 'all');
UPDATE kb.corpus SET needs_confirmation = false, splitter_profile = 'decimal' WHERE corpus_key = 'empty';

ROLLBACK;

\echo 'Self-test finished: every check above passed.'
