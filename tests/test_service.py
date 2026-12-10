import datetime as dt
import shutil
import subprocess
from pathlib import Path

import psycopg
import pytest

from citata import load
from citata.db import SCHEMA_DIR, connect
from citata.service import NotFound, Service, Session

TEXTS = Path(__file__).parent / "texts"


@pytest.fixture
def svc(kb):
    def make(as_of=dt.date(2025, 6, 30), groups=()):
        conn = connect(kb)
        return Service(conn, Session(person="tester", as_of=as_of, groups=groups, session_id="s1"))

    return make


@pytest.mark.skipif(shutil.which("psql") is None, reason="needs psql")
def test_schema_selftest(make_db):
    files = [str(SCHEMA_DIR / f) for f in ("kb.sql", "search.sql", "selftest.sql")]
    args = ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", make_db()]
    for f in files:
        args += ["-f", f]
    out = subprocess.run(args, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "every check above passed" in out.stdout


def test_search_answers_for_the_session_date(svc):
    old = svc(dt.date(2025, 6, 30)).kb_search("移交档案管理人员")
    assert [h["citation"] for h in old["hits"]] == ["DAM@2024-12-01#第四条"]
    assert "三十日" in old["hits"][0]["snippet"]
    assert old["hits"][0]["newer_version_exists"] is True
    new = svc(dt.date(2026, 8, 1)).kb_search("移交档案管理人员")
    assert [h["citation"] for h in new["hits"]] == ["DAM@2026-05-01#第四条"]
    assert "十五日" in new["hits"][0]["snippet"]
    assert svc(dt.date(2024, 6, 1)).kb_search("移交档案管理人员")["hits"] == []


def test_search_needs_every_word_and_ranks_headings(svc):
    hits = svc().kb_search("电子档案 开放格式")["hits"]
    assert [h["citation"] for h in hits] == ["DAM@2024-12-01#第六条"]
    assert svc().kb_search("电子档案 不存在的词")["hits"] == []


def test_synonyms_widen_search(svc):
    assert [h["citation"] for h in svc().kb_search("数字档案 开放格式")["hits"]] == ["DAM@2024-12-01#第六条"]


def test_search_filters_and_corpus(svc):
    s = svc()
    assert s.kb_search("仓库", corpus="std")["hits"]
    assert s.kb_search("仓库", corpus="law")["hits"] == []
    assert s.kb_search("档案", filters={"doc_type": "规程"})["hits"] == []
    assert s.kb_search("档案", filters={"work": "DAM"}, limit=3)["truncated"] is True


def test_search_finds_a_citation_first(svc):
    hits = svc().kb_search("《示例档案管理办法》第3条")["hits"]
    assert hits[0]["citation"] == "DAM@2024-12-01#第三条" and hits[0]["match"] == "citation"


def test_english_corpus_without_dates(svc):
    hits = svc(dt.date(2000, 1, 1)).kb_search("spreads depth", corpus="paper")["hits"]
    assert [h["citation"] for h in hits] == ["OB2025@2025-01-01#Results"]


def test_postgres_configuration_stems(svc):
    # pg:english: "spread" and "rising" match "Spreads ... rises"; "the" is a stop word.
    hits = svc().kb_search("the spread rising", corpus="paper")["hits"]
    assert [h["citation"] for h in hits] == ["OB2025@2025-01-01#Results"]


def test_read_rule(svc):
    assert "restricted" not in [c["corpus_key"] for c in svc().corpora()]
    with pytest.raises(NotFound):
        svc().kb_get("SECRET#第一条")
    assert svc(groups=("legal",)).kb_get("SECRET#第一条")["citation"] == "SECRET@2024-12-01#第一条"
    hits = svc(groups=("legal",)).kb_search("开放格式")["hits"]
    assert {h["corpus"] for h in hits} == {"law", "restricted"}


def test_get_with_pinpoint_context_and_newer_version(svc):
    r = svc().kb_get("《示例档案管理办法》第三条第二款第二项", context=1)
    assert r["citation"] == "DAM@2024-12-01#第三条"
    assert r["pinpoint"] == {"ref": "第二款/第二项", "text": "（二）遵守保密纪律；"}
    assert [c["citation"] for c in r["context"]] == ["DAM@2024-12-01#第二条", "DAM@2024-12-01#第四条"]
    assert r["version"]["status_on_as_of"] == "in force"
    assert r["superseded_by"] == {
        "version_date": "2026-05-01",
        "citation": "DAM@2026-05-01#第三条",
        "text_changed": False,
    }
    assert svc().kb_get("DAM#第四条")["superseded_by"]["text_changed"] is True


def test_an_exact_version_resolves_after_it_ended(svc):
    r = svc(dt.date(2027, 1, 1)).kb_get("DAM@2024-12-01#第四条")
    assert "三十日" in r["text"]
    assert r["version"]["status_on_as_of"] == "superseded"
    assert r["version"]["effective_to"] == "2026-07-01"


def test_get_errors(svc):
    with pytest.raises(NotFound):
        svc().kb_get("DAM#第九十条")
    with pytest.raises(NotFound):
        svc().kb_get("NOPE#第一条")
    with pytest.raises(NotFound):
        svc(dt.date(2024, 1, 1)).kb_get("DAM#第一条")


def test_versions_show_changes(svc):
    r = svc().kb_versions("DAM")
    assert [v["version_date"] for v in r["versions"]] == ["2024-12-01", "2026-05-01"]
    assert r["versions"][0]["end_reason"] == "amended"
    assert r["versions"][1]["changes_from_previous"] == {
        "added": [],
        "removed": [],
        "changed": ["第二条", "第四条", "第七条"],
    }
    assert svc().kb_versions("示例档案管理办法")["work"]["cite_key"] == "DAM"


def test_related(svc):
    r = svc().kb_related("WH1#3.1.2")
    assert r["relations"] == [
        {"kind": "interprets", "direction": "outgoing", "target": "DAM@2024-12-01#第六条", "title": "示例档案管理办法"}
    ]
    assert r["external_links"][0]["object_id"] == "R-17"
    back = svc().kb_related("DAM@2024-12-01#第六条")
    assert back["relations"][0]["direction"] == "incoming"


def test_check_quote(svc):
    s = svc()
    r = s.check_quote("DAM#第三条第二款", "遵守 保密纪律", dt.date(2025, 3, 1))
    assert r == {"resolves": True, "citation": "DAM@2024-12-01#第三条", "quote_found": True, "in_force_on": True}
    assert s.check_quote("DAM@2024-12-01#第四条", "三十日", dt.date(2026, 8, 1))["in_force_on"] is False
    assert s.check_quote("DAM#第三条", "不存在", None)["quote_found"] is False
    assert s.check_quote("DAM#第九十条", None, None)["resolves"] is False


def test_access_log(svc):
    s = svc()
    s.kb_search("档案 保存")
    row = s.conn.execute("SELECT * FROM kb.access_log WHERE action = 'search' ORDER BY log_id DESC LIMIT 1").fetchone()
    assert row["person"] == "tester" and row["session_id"] == "s1" and row["detail"]["query"] == "档案 保存"


def test_unconfirmed_version_is_not_visible(empty_db):
    with connect(empty_db) as conn:
        load.add_corpus(conn, "law", "Laws", "zh", "cjk_bigram", "legal_zh")
        load.load_version(
            conn,
            "law",
            "DAM",
            "示例档案管理办法",
            TEXTS / "law_v1.txt",
            dt.date(2024, 12, 1),
            effective_from=dt.date(2025, 1, 1),
        )
        s = Service(conn, Session(person="t", as_of=dt.date(2025, 6, 1)))
        assert s.kb_search("档案")["hits"] == []
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        assert s.kb_search("档案")["hits"]


def test_a_file_that_fails_its_checks_is_not_loaded(empty_db):
    with connect(empty_db) as conn:
        load.add_corpus(conn, "law", "Laws", "zh", "cjk_bigram", "legal_zh")
        with pytest.raises(load.LoadRefused) as e:
            load.load_version(conn, "law", "BAD", "示例规则", TEXTS / "law_broken.txt", dt.date(2024, 1, 1))
        assert e.value.problems
        assert conn.execute("SELECT count(*) AS n FROM kb.work").fetchone() == {"n": 0}


def test_confirmed_text_cannot_change(kb):
    with connect(kb) as conn, pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("UPDATE kb.provision SET body = 'x' WHERE path = '第一条'")


@pytest.mark.parametrize("tok", ["pdb:jieba", "pg:no_such_config", "jieba", "simple"])
def test_unavailable_tokenizer_refused(empty_db, tok):
    # pdb:* needs the ParadeDB index, which this database does not have.
    with connect(empty_db) as conn, pytest.raises(load.LoadRefused):
        load.add_corpus(conn, "x", "X", "zh", tok, "legal_zh")


def test_reindex(kb):
    with connect(kb) as conn:
        assert load.reindex(conn, "std") == 7
