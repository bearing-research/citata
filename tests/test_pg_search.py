"""The pg_search backend (ParadeDB, BM25): pdb:jieba, pdb:icu and pdb:english. Runs only where the server has
pg_search (a ParadeDB container, or CITATA_TEST_PG_SEARCH=1); elsewhere every test here is skipped."""

import datetime as dt

import pytest

from citata import browse, load
from citata import search as fts
from citata.db import connect, install_schema


@pytest.fixture
def svc(kb_pdb, service):
    """A Service on the pg_search knowledge base: `svc(as_of)`."""
    return lambda as_of=dt.date(2025, 6, 30): service(kb_pdb, as_of)


def test_rows_go_to_the_bm25_table(kb_pdb):
    with connect(kb_pdb) as conn:
        assert conn.execute("SELECT count(*) AS n FROM kb.search_text").fetchone() == {"n": 26}
        assert conn.execute("SELECT count(*) AS n FROM kb.search_doc").fetchone() == {"n": 0}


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
    # A question typed as one run of characters: ParadeDB cuts it into words and BM25 ranks the article first.
    r = svc().search_provisions("电子档案应该用什么格式保存？")
    assert r["match_mode"] == "any" and r["hits"][0]["citation"] == "DAM@2024-12-01#第六条"


@pytest.fixture
def three_corpora(kb_pdb, make_db, texts) -> str:
    """The same test regulation in three pdb:jieba corpora: `law` and `other`, open to all, and `restricted`,
    which only the group 'legal' may read. (`kb_pdb` is asked for so this is skipped without pg_search.)"""
    dsn = make_db()
    day = dt.date(2024, 12, 1)
    with connect(dsn) as conn:
        install_schema(conn, pg_search=True)
        for corpus, key, rule, doc_type in (
            ("law", "DAM", "all", "办法"),
            ("other", "OTHER", "all", "规程"),
            ("restricted", "SECRET", "legal", "办法"),
        ):
            load.add_corpus(conn, corpus, corpus, "zh", "pdb:jieba", "legal_zh", read_rule=rule)
            load.load_version(
                conn,
                corpus,
                key,
                f"示例规定（{key}）",
                texts / "law_v1.txt",
                day,
                effective_from=dt.date(2025, 1, 1),
                doc_type=doc_type,
            )
            load.confirm(conn, key, day, "librarian")
    return dsn


def test_any_word_stays_inside_the_corpus_and_the_filters(three_corpora, service):
    svc = service(three_corpora)
    # The word that matches comes last: the condition joined without brackets let it escape what stood before it.
    r = svc.search_provisions("飞机 开放", limit=50)
    assert r["match_mode"] == "any"
    cites = [h["citation"] for h in r["hits"]]
    assert cites and len(cites) == len(set(cites))
    assert {h["corpus"] for h in r["hits"]} == {"law", "other"}  # never the corpus this session may not read
    one = svc.search_provisions("飞机 开放", corpus="law", limit=50)
    assert one["match_mode"] == "any" and {h["corpus"] for h in one["hits"]} == {"law"}
    kind = svc.search_provisions("开放 飞机", filters={"doc_type": "规程"}, limit=50)
    assert kind["match_mode"] == "any" and {h["corpus"] for h in kind["hits"]} == {"other"}
    legal = service(three_corpora, groups=["legal"]).search_provisions("飞机 开放", corpus="restricted", limit=50)
    assert {h["corpus"] for h in legal["hits"]} == {"restricted"}


def test_synonyms(svc):
    assert "DAM@2024-12-01#第六条" in [h["citation"] for h in svc().search_provisions("数字档案")["hits"]]
    # a listed term inside a compound word (数字档案应当 -> 电子档案应当), every word required
    r = svc().search_provisions("数字档案应当 开放格式")
    assert r["match_mode"] == "all" and "DAM@2024-12-01#第六条" in [h["citation"] for h in r["hits"]]


def test_filters_and_ranking(svc):
    hits = svc().search_provisions("档案", filters={"doc_type": "办法"}, limit=50)["hits"]
    assert len(hits) >= 5
    ranks = [h["rank"] for h in hits]
    assert ranks == sorted(ranks, reverse=True)
    assert svc().search_provisions("档案", filters={"doc_type": "规程"})["hits"] == []


def test_citation_still_found_first(svc):
    hits = svc().search_provisions("《示例档案管理办法》第3条")["hits"]
    assert hits[0]["citation"] == "DAM@2024-12-01#第三条" and hits[0]["match"] == "citation"


def test_tokenizers_offered(kb_pdb):
    from citata.search import known_tokenizers

    with connect(kb_pdb) as conn:
        known = known_tokenizers(conn.cursor())
    assert {"pdb:jieba", "pdb:icu", "pdb:english", "pg:english", "cjk_bigram"} <= set(known)


def test_icu_field(svc):
    hits = svc().search_provisions("depth", corpus="paper_icu")["hits"]
    assert [h["citation"] for h in hits] == ["OB_ICU@2025-01-01#Results"]


def test_english_field_stems(svc):
    hits = svc().search_provisions("spread rising", corpus="paper_english")["hits"]
    assert [h["citation"] for h in hits] == ["OB_ENGLISH@2025-01-01#Results"]
    assert svc().search_provisions("spread rising", corpus="paper_icu")["hits"] == []  # icu does not stem


def test_explaining(svc):
    """What the browsing pages show for pdb:* corpora: how a word is cut, what the index holds for a provision,
    and whether one word matches it."""
    s = svc()
    cur = s.conn.cursor()
    assert fts.query_tokens(cur, "pdb:jieba", "电子档案")["tokens"] == ["电子", "档案"]
    assert fts.query_tokens(cur, "pdb:english", "Running walls")["tokens"] == ["run", "wall"]
    pid = s.conn.execute(
        """SELECT p.provision_id FROM kb.provision p JOIN kb.version v USING (version_id)
            JOIN kb.work w USING (work_id) WHERE w.cite_key = 'DAM' AND v.version_date = '2024-12-01'
              AND p.path = '第六条'"""
    ).fetchone()["provision_id"]
    held = fts.indexed(cur, "pdb:jieba", pid)
    assert held is not None and "开放" in held["body"]
    assert fts.matches(cur, "pdb:jieba", pid, "开放") is True
    assert fts.matches(cur, "pdb:jieba", pid, "飞机") is False
    assert fts.matches(cur, "pdb:jieba", pid, "，") is None  # nothing to search
    out = browse.Browser(s).explain("开放 飞机", None, pid)
    (law,) = out["corpora"]
    # No provision has both words, so it is explained as search_provisions runs it: any word.
    assert law["match_mode"] == "any" and law["target"]["position"] == 1
    assert [a["matches"] for t in law["target"]["words"] for a in t["alternatives"]] == [True, False]
    for tok in ("icu", "english"):  # the fields of other tokenizers are aliased
        pid = s.conn.execute(
            """SELECT p.provision_id FROM kb.provision p JOIN kb.version v USING (version_id)
                JOIN kb.work w USING (work_id) WHERE w.cite_key = %s ORDER BY p.ordinal LIMIT 1""",
            (f"OB_{tok.upper()}",),
        ).fetchone()["provision_id"]
        held = fts.indexed(cur, f"pdb:{tok}", pid)
        assert held is not None and held["body"] and "heading" in held
    v = browse.Browser(s).version("DAM", dt.date(2024, 12, 1))["version"]
    assert v["indexed"] == v["provisions"] > 0


def test_numbers_match_however_written(svc):
    # The text says 三十日内; the index and the query are both normalised (citata.normalize).
    for q in ("三十日 移交", "30日 移交", "３０日 移交"):
        assert [h["citation"] for h in svc().search_provisions(q, match="all")["hits"]] == ["DAM@2024-12-01#第四条"], q


def test_expansion_on_dictionary_words(svc):
    r = svc().expand_question(["DAM#第四条"], "经办人员多久内要交档案")
    terms = [t["term"] for t in r["terms"]]
    assert "移交" in terms and "经办" not in terms  # jieba's words; the question's own are left out
    hit = next(h for h in r["hits"] if h["citation"] == "DAM@2024-12-01#第五条")
    assert hit["via"]["term"] == "移交"


def test_expansion_on_an_aliased_field(svc):
    r = svc().expand_question(["OB_ENGLISH#Results"], "what happens to spreads")
    assert all(t["term"] != "spread" for t in r["terms"])


def test_a_token_is_searched_as_it_was_counted(kb_pdb):
    with connect(kb_pdb) as conn:
        cur = conn.cursor()
        on = dt.date(2025, 6, 30)
        tokens = sorted({t for s in fts.text_tokens(cur, "pdb:jieba", "zh", ["电子档案应当以开放格式保存"]) for t in s})
        _, df = fts.doc_freq(cur, "law", "pdb:jieba", on, tokens)
        assert df["开放"] == 1
        for t in tokens:
            assert len(fts.token_search(cur, "law", "pdb:jieba", t, on, 100)) == df[t], t


def test_a_stem_is_matched_as_the_index_holds_it(kb_pdb):
    """Stemming a stem can change it (agreed: agre, then agr); a token is counted and searched as it is held."""
    with connect(kb_pdb) as conn:
        cur = conn.cursor()
        on = dt.date(2025, 6, 30)
        tokens = sorted(
            {t for s in fts.text_tokens(cur, "pdb:english", "en", ["Spreads narrow when depth rises."]) for t in s}
        )
        _, df = fts.doc_freq(cur, "paper_english", "pdb:english", on, tokens)
        assert all(df[t] == 1 for t in tokens), df
        for t in tokens:
            assert len(fts.token_search(cur, "paper_english", "pdb:english", t, on, 100)) == df[t], t
