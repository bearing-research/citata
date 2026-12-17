"""The pg_textsearch backend: bm25:cjk_bigram and bm25:english, found through the tsvector index and ranked by BM25.
Runs only where the server has pg_textsearch (the image in deploy/postgres); elsewhere every test here is skipped."""

import datetime as dt

import pytest
from typer.testing import CliRunner

from citata import browse, cli, load
from citata import search as fts
from citata.db import SearchIndexExists, add_search, applied, connect, install_schema, upgrade


@pytest.fixture
def svc(kb_bm25, service):
    """A Service on the pg_textsearch knowledge base: `svc(as_of)`."""
    return lambda as_of=dt.date(2025, 6, 30): service(kb_bm25, as_of)


def _one(conn, sql: str, params: tuple = ()) -> dict:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return row


def _count(conn, table: str) -> int:
    return _one(conn, f"SELECT count(*) AS n FROM {table}")["n"]


def _pid(conn, key: str, path: str, version_date: str = "2024-12-01") -> int:
    return _one(
        conn,
        """SELECT p.provision_id FROM kb.provision p JOIN kb.version v USING (version_id) JOIN kb.work w USING (work_id)
            WHERE w.cite_key = %s AND v.version_date = %s AND p.path = %s""",
        (key, version_date, path),
    )["provision_id"]


def test_rows_go_to_both_tables(kb_bm25):
    with connect(kb_bm25) as conn:
        doc = _count(conn, "kb.search_doc")
        assert doc > 0 and _count(conn, "kb.search_bm25") == doc
        row = _one(conn, "SELECT body FROM kb.search_bm25 WHERE provision_id = %s", (_pid(conn, "DAM", "第六条"),))
        assert "开放" in row["body"].split()  # bigrams, one token each


def test_tokenizers_offered(kb_bm25):
    with connect(kb_bm25) as conn:
        known = fts.known_tokenizers(conn.cursor())
    assert {"bm25:cjk_bigram", "bm25:english", "cjk_bigram", "pg:english"} <= set(known)
    assert not any(t.startswith("pdb:") for t in known)


def test_search_answers_for_the_session_date(svc):
    old = svc(dt.date(2025, 6, 30)).search_provisions("移交 清单")["hits"]
    assert [h["citation"] for h in old] == ["DAM@2024-12-01#第五条"]
    new = svc(dt.date(2026, 8, 1)).search_provisions("移交 清单")["hits"]
    assert [h["citation"] for h in new] == ["DAM@2026-05-01#第五条"]
    assert svc(dt.date(2024, 6, 1)).search_provisions("移交 清单")["hits"] == []


def test_every_word_is_required(svc):
    hits = svc().search_provisions("开放 格式")["hits"]
    assert [h["citation"] for h in hits] == ["DAM@2024-12-01#第六条"]
    assert hits[0]["match"] == "full_text" and hits[0]["rank"] > 0
    assert svc().search_provisions("开放 飞机", match="all")["hits"] == []


def test_any_word_when_every_word_finds_nothing(svc):
    r = svc().search_provisions("开放 飞机")
    assert r["match_mode"] == "any" and "DAM@2024-12-01#第六条" in [h["citation"] for h in r["hits"]]
    assert svc().search_provisions("开放 格式")["match_mode"] == "all"
    # A question typed as one run of characters: BM25 ranks the article holding its rarer bigrams first.
    r = svc().search_provisions("电子档案应该用什么格式保存？")
    assert r["match_mode"] == "any" and r["hits"][0]["citation"] == "DAM@2024-12-01#第六条"


def test_bm25_ranks_any_word_only(kb_bm25):
    """Every word required, hits are ranked by ts_rank_cd (proximity, headings); any word, by BM25 (rare words)."""
    with connect(kb_bm25) as conn:
        cur = conn.cursor()
        on = dt.date(2025, 6, 30)
        _, every, _ = fts.plan(cur, "law", "bm25:cjk_bigram", "开放 格式", on, {}, 10)
        _, any_, params = fts.plan(cur, "law", "bm25:cjk_bigram", "开放 格式", on, {}, 10, match="any")
        assert "ts_rank_cd" in every and "<@>" not in every
        assert "<@>" in any_ and params["bx"] == "kb.search_bm25_cjk_bigram"
        assert set(params["bq"].split()) == {"开放", "格式"}


def test_filters_and_ranking(svc):
    hits = svc().search_provisions("档案", filters={"doc_type": "办法"}, limit=50)["hits"]
    assert len(hits) >= 5
    ranks = [h["rank"] for h in hits]
    assert ranks == sorted(ranks, reverse=True) and all(r > 0 for r in ranks)
    assert svc().search_provisions("档案", filters={"doc_type": "规程"})["hits"] == []


def test_synonyms(svc):
    assert "DAM@2024-12-01#第六条" in [h["citation"] for h in svc().search_provisions("数字档案")["hits"]]
    r = svc().search_provisions("数字档案应当 开放格式")  # a listed term inside a compound word
    assert r["match_mode"] == "all" and "DAM@2024-12-01#第六条" in [h["citation"] for h in r["hits"]]


def test_numbers_match_however_written(svc):
    for q in ("三十日 移交", "30日 移交", "３０日 移交"):
        assert [h["citation"] for h in svc().search_provisions(q, match="all")["hits"]] == ["DAM@2024-12-01#第四条"], q


def test_english_stems(svc):
    hits = svc().search_provisions("spread rising", corpus="paper")["hits"]
    assert [h["citation"] for h in hits] == ["OB2025@2025-01-01#Results"]
    assert hits[0]["rank"] > 0


def test_explaining(svc):
    s = svc()
    cur = s.conn.cursor()
    assert fts.query_tokens(cur, "bm25:cjk_bigram", "电子档案")["tokens"] == ["电子", "子档", "档案"]
    assert fts.query_tokens(cur, "bm25:english", "Running walls")["tokens"] == ["run", "wall"]
    pid = _pid(s.conn, "DAM", "第六条")
    held = fts.indexed(cur, "bm25:cjk_bigram", pid)
    assert held is not None and "开放" in held["tsvector"] and "开放" in held["bm25_text"]
    assert fts.matches(cur, "bm25:cjk_bigram", pid, "开放") is True
    assert fts.matches(cur, "bm25:cjk_bigram", pid, "飞机") is False
    out = browse.Browser(s).explain("开放 飞机", None, pid)
    (law,) = out["corpora"]
    assert law["match_mode"] == "any" and law["target"]["position"] == 1
    v = browse.Browser(s).version("DAM", dt.date(2024, 12, 1))["version"]
    assert v["indexed"] == v["provisions"] > 0


def test_a_token_is_searched_as_it_was_counted(kb_bm25):
    with connect(kb_bm25) as conn:
        cur = conn.cursor()
        on = dt.date(2025, 6, 30)
        texts = ["电子档案应当以开放格式保存"]
        tokens = sorted({t for s in fts.text_tokens(cur, "bm25:cjk_bigram", "zh", texts) for t in s})
        _, df = fts.doc_freq(cur, "law", "bm25:cjk_bigram", on, tokens)
        assert df["开放"] == 1
        for t in tokens:
            hits = fts.token_search(cur, "law", "bm25:cjk_bigram", t, on, 100)
            assert len(hits) == df[t], t
            assert all(h["rank"] > 0 for h in hits), t


def test_expansion(svc):
    r = svc().expand_question(["DAM#第四条"], "经办人员多久内要交档案")
    assert "DAM@2024-12-01#第五条" in [h["citation"] for h in r["hits"]]


def test_leaving_bm25_drops_the_copy(make_db, bm25, texts):
    """A corpus switched from bm25:cjk_bigram to cjk_bigram and reindexed leaves nothing in kb.search_bm25, where it
    would weigh on the index's statistics."""
    if not bm25:
        pytest.skip("needs pg_textsearch (the image in deploy/postgres)")
    dsn = make_db()
    with connect(dsn) as conn:
        install_schema(conn, bm25=True)
        load.add_corpus(conn, "law", "Test regulations", "zh", "bm25:cjk_bigram", "legal_zh")
        load.load_version(conn, "law", "DAM", "示例档案管理办法", texts / "law_v1.txt", dt.date(2024, 12, 1))
        assert _count(conn, "kb.search_bm25") > 0
        conn.execute("UPDATE kb.corpus SET tokenizer = 'cjk_bigram' WHERE corpus_key = 'law'")
        load.reindex(conn)
        assert _count(conn, "kb.search_bm25") == 0


def test_any_word_without_its_bm25_index(make_db, bm25, texts):
    """A corpus whose tokenizer names a BM25 index the database lacks (set by hand) is found every word as its
    tsvector finds it; any word raises UnknownTokenizer, which search_provisions skips, instead of failing in SQL."""
    if not bm25:
        pytest.skip("needs pg_textsearch (the image in deploy/postgres)")
    dsn = make_db()
    on = dt.date(2025, 6, 30)
    with connect(dsn) as conn:
        install_schema(conn, bm25=True)
        load.add_corpus(conn, "law", "Test regulations", "zh", "bm25:cjk_bigram", "legal_zh")
        load.load_version(
            conn,
            "law",
            "DAM",
            "示例档案管理办法",
            texts / "law_v1.txt",
            dt.date(2024, 12, 1),
            effective_from=dt.date(2025, 1, 1),
        )
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        conn.execute("DROP INDEX kb.search_bm25_cjk_bigram")
        cur = conn.cursor()
        assert fts.search(cur, "law", "bm25:cjk_bigram", "移交 清单", on, {}, 10)
        with pytest.raises(fts.UnknownTokenizer, match="search_bm25_cjk_bigram"):
            fts.search(cur, "law", "bm25:cjk_bigram", "移交 清单", on, {}, 10, "any")


def test_add_search_to_an_existing_database(make_db, bm25, texts, monkeypatch):
    """A database made without the BM25 table gets it later (`citata add-search bm25`), once."""
    if not bm25:
        pytest.skip("needs pg_textsearch (the image in deploy/postgres)")
    dsn = make_db()
    with connect(dsn) as conn:
        install_schema(conn)
        assert "bm25:cjk_bigram" not in fts.known_tokenizers(conn.cursor())
    monkeypatch.setenv("CITATA_DSN", dsn)
    result = CliRunner().invoke(cli.app, ["add-search", "bm25"])
    assert result.exit_code == 0, result.output
    again = CliRunner().invoke(cli.app, ["add-search", "bm25"])
    assert again.exit_code == 2 and "already has kb.search_bm25" in again.output
    with connect(dsn) as conn:
        assert "bm25:cjk_bigram" in fts.known_tokenizers(conn.cursor())
        with pytest.raises(SearchIndexExists):
            add_search(conn, "bm25")


@pytest.mark.parametrize("name", ["zhparser", "jieba"])
def test_chinese_word_splitters(make_db, bm25, texts, service, name):
    """Where the server has a Chinese word splitter (the image in deploy/postgres has zhparser and pg_jieba),
    bm25.sql makes its configuration and index, and a corpus on it searches like one on bigrams."""
    if not bm25:
        pytest.skip("needs pg_textsearch (the image in deploy/postgres)")
    tok = f"bm25:{name}"
    dsn = make_db()
    with connect(dsn) as conn:
        install_schema(conn, bm25=True)
        if tok not in fts.known_tokenizers(conn.cursor()):
            pytest.skip(f"the server has no {name}")
        load.add_corpus(conn, "law", "Test regulations", "zh", tok, "legal_zh")
        load.load_version(
            conn,
            "law",
            "DAM",
            "示例档案管理办法",
            texts / "law_v1.txt",
            dt.date(2024, 12, 1),
            doc_type="办法",
            effective_from=dt.date(2025, 1, 1),
        )
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        assert _count(conn, "kb.search_bm25") == _count(conn, "kb.search_doc") > 0
        assert "开放" in fts.query_tokens(conn.cursor(), tok, "开放格式")["tokens"]
    svc = service(dsn, dt.date(2025, 6, 30))
    assert [h["citation"] for h in svc.search_provisions("开放 格式")["hits"]] == ["DAM@2024-12-01#第六条"]
    for q in ("三十日 移交", "30日 移交"):
        assert "DAM@2024-12-01#第四条" in [h["citation"] for h in svc.search_provisions(q)["hits"]], q
    r = svc.search_provisions("电子档案应该用什么格式保存？")
    assert r["hits"] and r["hits"][0]["citation"] == "DAM@2024-12-01#第六条", r


def test_upgrade_adds_the_word_splitters(make_db, bm25):
    """A database whose kb.search_bm25 predates the Chinese word splitters gets their indexes from `citata upgrade`,
    as many as a new database has on this server."""
    if not bm25:
        pytest.skip("needs pg_textsearch (the image in deploy/postgres)")
    with connect(make_db()) as conn:
        install_schema(conn, bm25=True)
        fresh = fts.known_tokenizers(conn.cursor())
        conn.execute("DROP INDEX IF EXISTS kb.search_bm25_zhparser")
        conn.execute("DROP INDEX IF EXISTS kb.search_bm25_jieba")
        conn.execute("ALTER TABLE kb.schema_upgrade DISABLE TRIGGER USER")
        conn.execute("DELETE FROM kb.schema_upgrade WHERE name = 'chinese_word_splitters'")
        conn.execute("ALTER TABLE kb.schema_upgrade ENABLE TRIGGER USER")
        assert upgrade(conn) == ["chinese_word_splitters"]
        assert fts.known_tokenizers(conn.cursor()) == fresh
        assert applied(conn) == ["baseline", "chinese_word_splitters"]
