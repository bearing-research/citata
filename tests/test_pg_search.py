"""The pg_search backend (ParadeDB, BM25): pdb:jieba, pdb:icu and pdb:english. Runs only where the server has pg_search; CI runs it on
ParadeDB's image. Elsewhere every test here is skipped."""

import datetime as dt

import pytest

from citata.db import connect
from citata.service import Service, Session


@pytest.fixture
def svc(kb_bm25):
    conns = []

    def make(as_of=dt.date(2025, 6, 30)):
        conns.append(connect(kb_bm25))
        return Service(conns[-1], Session(person="tester", as_of=as_of))

    yield make
    for c in conns:
        c.close()


def test_rows_go_to_the_bm25_table(kb_bm25):
    with connect(kb_bm25) as conn:
        assert conn.execute("SELECT count(*) AS n FROM kb.search_text").fetchone() == {"n": 26}
        assert conn.execute("SELECT count(*) AS n FROM kb.search_doc").fetchone() == {"n": 0}


def test_search_answers_for_the_session_date(svc):
    old = svc(dt.date(2025, 6, 30)).kb_search("移交 清单")["hits"]
    assert [h["citation"] for h in old] == ["DAM@2024-12-01#第五条"]
    new = svc(dt.date(2026, 8, 1)).kb_search("移交 清单")["hits"]
    assert [h["citation"] for h in new] == ["DAM@2026-05-01#第五条"]
    assert svc(dt.date(2024, 6, 1)).kb_search("移交 清单")["hits"] == []


def test_every_word_is_required(svc):
    hits = svc().kb_search("开放 格式")["hits"]
    assert [h["citation"] for h in hits] == ["DAM@2024-12-01#第六条"]
    assert hits[0]["match"] == "full_text" and hits[0]["rank"] > 0
    assert svc().kb_search("开放 飞机")["hits"] == []


def test_synonyms(svc):
    assert "DAM@2024-12-01#第六条" in [h["citation"] for h in svc().kb_search("数字档案")["hits"]]


def test_filters_and_ranking(svc):
    hits = svc().kb_search("档案", filters={"doc_type": "办法"}, limit=50)["hits"]
    assert len(hits) >= 5
    ranks = [h["rank"] for h in hits]
    assert ranks == sorted(ranks, reverse=True)
    assert svc().kb_search("档案", filters={"doc_type": "规程"})["hits"] == []


def test_citation_still_found_first(svc):
    hits = svc().kb_search("《示例档案管理办法》第3条")["hits"]
    assert hits[0]["citation"] == "DAM@2024-12-01#第三条" and hits[0]["match"] == "citation"


def test_tokenizers_offered(kb_bm25):
    from citata.search import known_tokenizers

    with connect(kb_bm25) as conn:
        known = known_tokenizers(conn.cursor())
    assert {"pdb:jieba", "pdb:icu", "pdb:english", "pg:english", "cjk_bigram"} <= set(known)


def test_icu_field(svc):
    hits = svc().kb_search("depth", corpus="paper_icu")["hits"]
    assert [h["citation"] for h in hits] == ["OB_ICU@2025-01-01#Results"]


def test_english_field_stems(svc):
    hits = svc().kb_search("spread rising", corpus="paper_english")["hits"]
    assert [h["citation"] for h in hits] == ["OB_ENGLISH@2025-01-01#Results"]
    assert svc().kb_search("spread rising", corpus="paper_icu")["hits"] == []  # icu does not stem
