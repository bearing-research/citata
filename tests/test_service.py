"""The five tools, the quote check and loading, against the shared knowledge base (`svc`) or a fresh database."""

import datetime as dt
import hashlib
import re
import shutil
import subprocess

import psycopg
import pytest

from citata import load
from citata import search as fts
from citata.db import SCHEMA_DIR, connect
from citata.service import MAX_CHECKS, InvalidArgument, NotFound, Service, Session, _cite_as


@pytest.fixture
def svc(kb, service):
    """A Service on the shared knowledge base: `svc(as_of, groups)`."""
    return lambda as_of=dt.date(2025, 6, 30), groups=(): service(kb, as_of, groups)


@pytest.mark.skipif(shutil.which("psql") is None, reason="needs psql")
def test_schema_selftest(make_db):
    files = [str(SCHEMA_DIR / f) for f in ("kb.sql", "upgrades.sql", "search.sql", "selftest.sql")]
    args = ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", make_db()]
    for f in files:
        args += ["-f", f]
    out = subprocess.run(args, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "every check above passed" in out.stdout


def test_search_answers_for_the_session_date(svc):
    old = svc(dt.date(2025, 6, 30)).search_provisions("移交档案管理人员")
    assert [h["citation"] for h in old["hits"]] == ["DAM@2024-12-01#第四条"]
    assert "三十日" in old["hits"][0]["snippet"]
    assert old["hits"][0]["newer_version_exists"] is True
    assert old["hits"][0]["newer_version_from"] == "2026-07-01"  # adopted 2026-05-01, in force from 2026-07-01
    new = svc(dt.date(2026, 8, 1)).search_provisions("移交档案管理人员")
    assert [h["citation"] for h in new["hits"]] == ["DAM@2026-05-01#第四条"]
    assert "十五日" in new["hits"][0]["snippet"]
    assert svc(dt.date(2024, 6, 1)).search_provisions("移交档案管理人员")["hits"] == []


def test_search_needs_every_word_and_ranks_headings(svc):
    hits = svc().search_provisions("电子档案 开放格式")["hits"]
    assert [h["citation"] for h in hits] == ["DAM@2024-12-01#第六条"]
    assert svc().search_provisions("电子档案 不存在的词", match="all")["hits"] == []


def test_search_falls_back_to_any_word(svc):
    r = svc().search_provisions("电子档案 不存在的词")
    assert r["match_mode"] == "any" and r["hits"]
    assert svc().search_provisions("电子档案 不存在的词", match="any")["match_mode"] == "any"
    assert svc().search_provisions("电子档案 开放格式")["match_mode"] == "all"
    assert svc().search_provisions("飞机 轮船")["hits"] == []  # nothing has any of them either
    with pytest.raises(fts.UnknownMatch):
        svc().search_provisions("档案", match="some")


def test_synonyms_widen_search(svc):
    assert [h["citation"] for h in svc().search_provisions("数字档案 开放格式")["hits"]] == ["DAM@2024-12-01#第六条"]


def test_synonyms_inside_a_compound_word(svc):
    # 数字档案应当 is one word of the query; the listed term inside it is replaced by its equivalent (电子档案应当)
    r = svc().search_provisions("数字档案应当 开放格式")
    assert r["match_mode"] == "all" and [h["citation"] for h in r["hits"]] == ["DAM@2024-12-01#第六条"]


def test_compound_variants_only_when_the_words_as_typed_find_nothing(svc):
    s = svc()
    cur = s.conn.cursor()
    assert fts.terms(cur, "law", "数字档案应当", "cjk_bigram") == [["数字档案应当"]]
    assert fts.terms(cur, "law", "数字档案应当", "cjk_bigram", compounds=True) == [["数字档案应当", "电子档案应当"]]
    # 电子档案应当 is in the text as typed, so its variant 数字档案应当 is not searched or shown
    r = s.search_provisions("电子档案应当 开放格式")
    assert r["match_mode"] == "all" and [h["citation"] for h in r["hits"]] == ["DAM@2024-12-01#第六条"]
    plan = fts.plan(cur, "law", "cjk_bigram", "电子档案应当", dt.date(2026, 1, 1), {}, 10)
    assert plan[0] == [["电子档案应当"]]


def test_a_name_finds_its_provision_first(svc):
    r = svc().search_provisions("档案移交时限条款 是什么")
    first = r["hits"][0]
    assert first["citation"] == "DAM@2024-12-01#第四条" and first["match"] == "name"
    assert first["names"] == ["档案移交时限条款"]
    assert [h["citation"] for h in r["hits"]].count("DAM@2024-12-01#第四条") == 1
    # a word that is at least half of the name finds it; a shorter one does not
    assert svc().search_provisions("移交时限条款")["hits"][0]["match"] == "name"
    assert all(h["match"] != "name" for h in svc().search_provisions("时限")["hits"])
    # the name follows the article into the version in force
    assert (
        svc(dt.date(2026, 8, 1)).search_provisions("档案移交时限条款")["hits"][0]["citation"] == "DAM@2026-05-01#第四条"
    )
    # filters and read rules apply: SECRET's article has the same name, in a corpus only 'legal' reads
    assert svc().search_provisions("档案移交时限条款", filters={"doc_type": "规程"})["hits"] == []
    assert "SECRET@2024-12-01#第四条" not in [
        h["citation"] for h in svc().search_provisions("档案移交时限条款")["hits"]
    ]
    named = [
        h["citation"]
        for h in svc(groups=("legal",)).search_provisions("档案移交时限条款")["hits"]
        if h["match"] == "name"
    ]
    assert sorted(named) == ["DAM@2024-12-01#第四条", "SECRET@2024-12-01#第四条"]


def test_a_name_hit_does_not_stop_the_fallback_to_any_word(svc):
    r = svc().search_provisions("移交时限条款 不存在的词 电子档案")
    assert r["match_mode"] == "any" and r["hits"][0]["match"] == "name" and len(r["hits"]) > 1


def test_a_name_in_a_spaced_language_matches_whole_words_only(svc):
    s = svc()
    assert s.search_provisions("Overview of the BOOK STORAGE rules", corpus="paper")["hits"][0]["match"] == "name"
    for q in ("what is the book", "bookstorage", "storages"):
        assert all(h["match"] != "name" for h in s.search_provisions(q, corpus="paper")["hits"]), q


def test_get_shows_a_provisions_names(svc):
    assert svc().read_provision("DAM@2024-12-01#第四条")["names"] == [
        {"name": "档案移交时限条款", "source": "测试用名称表"}
    ]
    assert svc().read_provision("DAM@2024-12-01#第五条")["names"] == []


def test_search_filters_and_corpus(svc):
    s = svc()
    assert s.search_provisions("仓库", corpus="std")["hits"]
    assert s.search_provisions("仓库", corpus="law")["hits"] == []
    assert s.search_provisions("档案", filters={"doc_type": "规程"})["hits"] == []
    assert s.search_provisions("档案", filters={"work": "DAM"}, limit=3)["truncated"] is True


def test_search_finds_a_citation_first(svc):
    hits = svc().search_provisions("《示例档案管理办法》第3条")["hits"]
    assert hits[0]["citation"] == "DAM@2024-12-01#第三条" and hits[0]["match"] == "citation"
    # The filters apply to a citation hit too.
    hits = svc().search_provisions("DAM#第三条", filters={"work": "WH1"})["hits"]
    assert all(h["match"] != "citation" for h in hits)
    # A paragraph the article does not have is no citation hit.
    assert all(h["match"] != "citation" for h in svc().search_provisions("DAM#第三条第九款")["hits"])
    assert svc().search_provisions("DAM#第三条", filters={"work": "DAM"})["hits"][0]["match"] == "citation"


def test_english_corpus_without_dates(svc):
    hits = svc(dt.date(2000, 1, 1)).search_provisions("spreads depth", corpus="paper")["hits"]
    assert [h["citation"] for h in hits] == ["OB2025@2025-01-01#Results"]


def test_postgres_configuration_stems(svc):
    # pg:english: "spread" and "rising" match "Spreads ... rises"; "the" is a stop word.
    hits = svc().search_provisions("the spread rising", corpus="paper")["hits"]
    assert [h["citation"] for h in hits] == ["OB2025@2025-01-01#Results"]


def test_read_rule(svc):
    assert "restricted" not in [c["corpus_key"] for c in svc().corpora()]
    with pytest.raises(NotFound):
        svc().read_provision("SECRET#第一条")
    assert svc(groups=("legal",)).read_provision("SECRET#第一条")["citation"] == "SECRET@2024-12-01#第一条"
    hits = svc(groups=("legal",)).search_provisions("开放格式")["hits"]
    assert {h["corpus"] for h in hits} == {"law", "restricted"}


def test_get_with_pinpoint_context_and_newer_version(svc):
    r = svc().read_provision("《示例档案管理办法》第三条第二款第二项", context=1)
    assert r["citation"] == "DAM@2024-12-01#第三条"
    assert r["pinpoint"] == {"ref": "第二款/第二项", "text": "（二）遵守保密纪律；"}
    assert [c["citation"] for c in r["context"]] == ["DAM@2024-12-01#第二条", "DAM@2024-12-01#第四条"]
    assert r["version"]["status_on_as_of"] == "in force"
    # the newer version has not started on the session's day: the text read still applies
    assert r["superseded_by"] == {
        "version_date": "2026-05-01",
        "effective_from": "2026-07-01",
        "status_on_as_of": "not yet in force",
        "citation": "DAM@2026-05-01#第三条",
        "text_changed": False,
    }
    assert (
        svc(dt.date(2026, 8, 1)).read_provision("DAM@2024-12-01#第三条")["superseded_by"]["status_on_as_of"]
        == "in force"
    )
    assert svc().read_provision("DAM#第四条")["superseded_by"]["text_changed"] is True


def test_an_exact_version_resolves_after_it_ended(svc):
    r = svc(dt.date(2027, 1, 1)).read_provision("DAM@2024-12-01#第四条")
    assert "三十日" in r["text"]
    assert r["version"]["status_on_as_of"] == "superseded"
    assert r["version"]["effective_to"] == "2026-07-01"


def test_get_errors(svc):
    with pytest.raises(NotFound):
        svc().read_provision("DAM#第九十条")
    with pytest.raises(NotFound):
        svc().read_provision("NOPE#第一条")
    with pytest.raises(NotFound):
        svc(dt.date(2024, 1, 1)).read_provision("DAM#第一条")
    # A strict key that is not a citation key never falls back to titles; an empty reference matches nothing.
    with pytest.raises(NotFound):
        svc().read_provision("示例@2024-12-01#第一条")  # a substring of DAM's title
    with pytest.raises(NotFound):
        svc().list_versions(" ")
    assert svc().list_versions("示例档案管理办法")["work"]["cite_key"] == "DAM"  # a plain title still works
    assert svc().read_provision("《示例档案管理办法》第一条")["citation"].startswith("DAM@")


def test_versions_show_changes(svc):
    r = svc().list_versions("DAM")
    assert [v["version_date"] for v in r["versions"]] == ["2024-12-01", "2026-05-01"]
    assert r["versions"][0]["end_reason"] == "amended"
    assert r["versions"][1]["changes_from_previous"] == {
        "added": [],
        "removed": [],
        "changed": ["第二条", "第四条", "第七条"],
        "moved": [],
    }
    assert svc().list_versions("示例档案管理办法")["work"]["cite_key"] == "DAM"


def test_related(svc):
    r = svc().list_related("WH1#3.1.2")
    assert r["relations"] == [
        {"kind": "interprets", "direction": "outgoing", "target": "DAM@2024-12-01#第六条", "title": "示例档案管理办法"}
    ]
    assert r["external_links"][0]["object_id"] == "R-17"
    back = svc().list_related("DAM@2024-12-01#第六条")
    assert back["relations"][0]["direction"] == "incoming"


def test_check_quote(svc):
    s = svc()
    r = s.check_quote("DAM#第三条第二款", "遵守 保密纪律", dt.date(2025, 3, 1))
    assert r == {
        "resolves": True,
        "citation": "DAM@2024-12-01#第三条",
        "cite_as": "《示例档案管理办法》（2024-12-01）第三条第二款",
        "text_hash": r["text_hash"],
        "quote_found": True,
        "in_force_on": True,
    }
    assert re.fullmatch(r"[0-9a-f]{64}", r["text_hash"])
    assert s.check_quote("DAM@2024-12-01#第四条", "三十日", dt.date(2026, 8, 1))["in_force_on"] is False
    assert s.check_quote("DAM#第三条", "不存在", None)["quote_found"] is False
    # A half-width form of the text's full-width one (，：；) is the same quotation; other words are not.
    assert s.check_quote("DAM#第四条", "三十日内,经办人员", None)["quote_found"] is True
    assert s.check_quote("DAM#第三条", "下列条件:\n(一)熟悉档案业务;", None)["quote_found"] is True
    assert s.check_quote("DAM#第四条", "三十日内,办理人员", None)["quote_found"] is False
    assert s.check_quote("DAM#第四条", "　 ", None)["quote_found"] is False  # white space alone quotes nothing
    assert s.check_quote("DAM#第九十条", None, None)["resolves"] is False
    # A reference to a work or version, not a provision, says so.
    r = s.check_quote("DAM@2024-12-01", "档案", None)
    assert r["resolves"] is False and "not a provision" in r["problem"]
    # An article that exists with a paragraph that does not is not a citation that resolves.
    r = s.check_quote("DAM@2024-12-01#第三条第九款", None, None)
    assert r["resolves"] is False and "第九款" in r["problem"]
    # Without a version date, `on` picks the version: the one in force that day, not on the session's date.
    later = svc(dt.date(2026, 8, 1))
    r = later.check_quote("DAM#第四条", "三十日", dt.date(2025, 6, 1))
    assert r["citation"] == "DAM@2024-12-01#第四条" and r["in_force_on"] and r["quote_found"]
    assert later.check_quote("DAM#第四条", None, None)["citation"] == "DAM@2026-05-01#第四条"


def test_access_log(svc):
    s = svc()
    s.search_provisions("档案 保存")
    row = s.conn.execute("SELECT * FROM kb.access_log WHERE action = 'search' ORDER BY log_id DESC LIMIT 1").fetchone()
    assert row["person"] == "tester" and row["session_id"] == "s1" and row["detail"]["query"] == "档案 保存"


def test_unconfirmed_version_is_not_visible(law_conn, load_dam, service):
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    s = service(law_conn, dt.date(2025, 6, 1))
    assert s.search_provisions("档案")["hits"] == []
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    assert s.search_provisions("档案")["hits"]


def test_a_file_that_fails_its_checks_is_not_loaded(law_conn, load_dam):
    with pytest.raises(load.LoadRefused) as e:
        load_dam(law_conn, "law_broken.txt")
    assert e.value.problems
    assert law_conn.execute("SELECT count(*) AS n FROM kb.work").fetchone() == {"n": 0}


def test_confirmed_text_cannot_change(kb):
    with connect(kb) as conn, pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("UPDATE kb.provision SET body = 'x' WHERE path = '第一条'")


@pytest.mark.parametrize("tok", ["pdb:jieba", "pg:no_such_config", "jieba", "simple"])
def test_unavailable_tokenizer_refused(conn, tok):
    # pdb:* needs the ParadeDB index, which this database does not have.
    with pytest.raises(load.LoadRefused):
        load.add_corpus(conn, "x", "X", "zh", tok, "legal_zh")


def test_reindex(kb):
    with connect(kb) as conn:
        assert load.reindex(conn, "std") == 7


def test_confirm_skips_a_draft_left_unconfirmed(law_conn, load_dam, service):
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    load_dam(law_conn, "law_v2.txt", dt.date(2025, 6, 1))  # a draft, never confirmed
    load_dam(law_conn, "law_v2.txt", dt.date(2026, 5, 1))
    load.confirm(law_conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
    rows = law_conn.execute(
        "SELECT version_date, effective_to, replaces_version_id IS NOT NULL AS r FROM kb.version ORDER BY 1"
    ).fetchall()
    assert [(str(r["version_date"]), str(r["effective_to"]), r["r"]) for r in rows] == [
        ("2024-12-01", "2026-07-01", False),
        ("2025-06-01", "None", True),
        ("2026-05-01", "None", True),
    ]
    assert service(law_conn, dt.date(2026, 8, 1)).read_provision("DAM#第一条")["citation"] == "DAM@2026-05-01#第一条"


def test_only_the_latest_version_of_an_undated_work_is_current(conn, texts, service):
    load.add_corpus(
        conn, "paper", "Papers", "en", "pg:english", "headings", needs_confirmation=False, has_effective_dates=False
    )
    for d in (dt.date(2025, 1, 1), dt.date(2025, 6, 1)):
        load.load_version(conn, "paper", "OB2025", "A paper", texts / "paper.md", d)
    s = service(conn, dt.date(2026, 1, 1))
    hits = s.search_provisions("spread")["hits"]
    assert hits and {h["citation"].split("#")[0] for h in hits} == {"OB2025@2025-06-01"}
    path = hits[0]["citation"].split("#")[1]
    assert s.read_provision(f"OB2025#{path}")["citation"] == f"OB2025@2025-06-01#{path}"


def test_a_dated_version_without_a_start_date_counts_from_its_version_date(conn, texts, service):
    load.add_corpus(conn, "guide", "Guides", "en", "pg:english", "headings", needs_confirmation=False)
    for d in (dt.date(2025, 1, 1), dt.date(2025, 6, 1)):
        load.load_version(conn, "guide", "G1", "A guide", texts / "paper.md", d)
    path = service(conn, dt.date(2026, 1, 1)).search_provisions("spread")["hits"][0]["citation"].split("#")[1]
    assert service(conn, dt.date(2025, 3, 1)).read_provision(f"G1#{path}")["citation"] == f"G1@2025-01-01#{path}"
    assert service(conn, dt.date(2025, 7, 1)).read_provision(f"G1#{path}")["citation"] == f"G1@2025-06-01#{path}"
    with pytest.raises(NotFound):
        service(conn, dt.date(2024, 12, 1)).read_provision(f"G1#{path}")
    # Status follows the same rule: the older version is superseded, not "in force", and neither was in force
    # before it was issued.
    statuses = {
        v["version_date"]: v["status_on_as_of"]
        for v in service(conn, dt.date(2026, 1, 1)).list_versions("G1")["versions"]
    }
    assert statuses == {"2025-01-01": "superseded", "2025-06-01": "in force (no start date)"}
    s = service(conn, dt.date(2026, 1, 1))
    assert s.check_quote(f"G1@2025-01-01#{path}", None, dt.date(2024, 12, 1))["in_force_on"] is False
    assert s.check_quote(f"G1@2025-01-01#{path}", None, dt.date(2025, 3, 1))["in_force_on"] is True


def test_related_leaves_out_unpublished_versions(law_conn, load_dam, texts, service):
    load.add_corpus(law_conn, "std", "Standards", "zh", "cjk_bigram", "decimal")
    load.load_version(law_conn, "std", "WH1", "示例标准", texts / "standard.txt", dt.date(2025, 3, 1))
    load.confirm(law_conn, "WH1", dt.date(2025, 3, 1), "librarian", effective_from=dt.date(2025, 6, 1))
    load_dam(law_conn)
    load.add_relation(law_conn, "interprets", "WH1@2025-03-01#3.1.2", "DAM@2024-12-01#第六条")  # DAM unconfirmed
    load.add_relation(law_conn, "cites", "WH1", "DAM")  # work to work: DAM has no published version yet
    s = service(law_conn, dt.date(2025, 7, 1))
    assert s.list_related("WH1#3.1.2")["relations"] == []
    assert s.list_related("WH1")["relations"] == []
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian", effective_from=dt.date(2025, 1, 1))
    assert s.list_related("WH1#3.1.2")["relations"][0]["target"] == "DAM@2024-12-01#第六条"
    assert s.list_related("WH1")["relations"][0]["target"] == "DAM"


def test_get_lists_what_amends_or_repeals_a_provision(law_conn, load_dam, texts, service):
    load.add_corpus(law_conn, "std", "Standards", "zh", "cjk_bigram", "decimal")
    load.load_version(law_conn, "std", "WH1", "示例标准", texts / "standard.txt", dt.date(2025, 3, 1))
    load.confirm(law_conn, "WH1", dt.date(2025, 3, 1), "librarian", effective_from=dt.date(2025, 6, 1))
    load_dam(law_conn)
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian", effective_from=dt.date(2025, 1, 1))
    load.add_relation(law_conn, "interprets", "WH1@2025-03-01#3.1.2", "DAM@2024-12-01#第六条")
    s = service(law_conn, dt.date(2025, 7, 1))
    assert s.read_provision("DAM#第六条")["changed_by"] == []  # an interpretation does not change the text
    load.add_relation(law_conn, "amends", "WH1@2025-03-01#3.1.2", "DAM@2024-12-01#第六条")
    load.add_relation(law_conn, "repeals", "WH1", "DAM")  # a whole work, and on the other side's work
    got = s.read_provision("DAM#第六条")["changed_by"]
    assert [(r["kind"], r["direction"], r["target"]) for r in got] == [
        ("amends", "incoming", "WH1@2025-03-01#3.1.2"),
        ("repeals", "incoming", "WH1"),
    ]
    assert s.read_provision("WH1#3.1.2")["changed_by"] == []  # outgoing: it does the amending
    # before the amending standard is in force (2025-06-01), nothing has changed the text yet
    assert service(law_conn, dt.date(2025, 4, 1)).read_provision("DAM#第六条")["changed_by"] == []
    # an article of the same work changing another is that work's own business, not a later document
    load.add_relation(law_conn, "amends", "DAM@2024-12-01#第五条", "DAM@2024-12-01#第六条")
    assert len(s.read_provision("DAM#第六条")["changed_by"]) == 2
    # a version of DAM issued after the standard already holds the change: nothing is listed against it
    load_dam(law_conn, "law_v2.txt", dt.date(2026, 5, 1))
    load.confirm(law_conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
    assert service(law_conn, dt.date(2026, 8, 1)).read_provision("DAM#第六条")["changed_by"] == []


def test_a_long_provision_warns_that_phrases_will_be_missed(conn, texts, service, tmp_path):
    long_text = tmp_path / "long.txt"
    long_text.write_text("第一条　" + "混凝土" * 6000 + "强度。\n第二条　本办法自公布之日起施行。\n", encoding="utf-8")
    load.add_corpus(conn, "law", "Laws", "zh", "cjk_bigram", "legal_zh", needs_confirmation=False)
    _, r = load.load_version(conn, "law", "LONG", "长条文", long_text, dt.date(2025, 1, 1))
    assert len(r.warnings) == 1 and r.warnings[0].startswith("第一条: search will miss some phrases")
    # The limit is real: the phrase at the end of the article is not found.
    assert service(conn, dt.date(2025, 6, 1)).search_provisions("土强度", match="all")["hits"] == []
    _, r = load.load_version(conn, "law", "SHORT", "短条文", texts / "law_v1.txt", dt.date(2025, 1, 1))
    assert r.warnings == []


def test_links_follow_an_unchanged_article_into_newer_versions(law_conn, load_dam, service):
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    load.add_relation(law_conn, "cites", "DAM@2024-12-01#第六条", "DAM@2024-12-01#第一条")  # 第六条 is unchanged
    load.add_relation(law_conn, "cites", "DAM@2024-12-01#第四条", "DAM@2024-12-01#第一条")  # 第四条 changes
    law_conn.execute(
        """INSERT INTO kb.external_link (system, object_kind, object_id, provision_id, added_by)
           SELECT 'checker', 'rule', 'R-' || p.path, p.provision_id, 'librarian'
             FROM kb.provision p JOIN kb.version v USING (version_id)
            WHERE v.version_date = '2024-12-01' AND p.path IN ('第四条', '第六条')"""
    )
    load_dam(law_conn, "law_v2.txt", dt.date(2026, 5, 1))
    load.confirm(law_conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
    s = service(law_conn, dt.date(2026, 8, 1))

    six = s.list_related("DAM#第六条")
    assert [(r["direction"], r["target"], r["made_on"]) for r in six["relations"]] == [
        ("outgoing", "DAM@2024-12-01#第一条", "DAM@2024-12-01#第六条")  # the target stays as it was made
    ]
    assert [(x["object_id"], x["made_on"]) for x in six["external_links"]] == [("R-第六条", "DAM@2024-12-01#第六条")]
    # The wording of 第四条 changed: its links stay with the version they were made on.
    four = s.list_related("DAM#第四条")
    assert four["relations"] == [] and four["external_links"] == []
    old = s.list_related("DAM@2024-12-01#第四条")
    assert [x["object_id"] for x in old["external_links"]] == ["R-第四条"]
    assert "made_on" not in old["external_links"][0] and "made_on" not in old["relations"][0]

    # Made again on the newer version: listed once, as its own.
    load.add_relation(law_conn, "cites", "DAM@2026-05-01#第六条", "DAM@2024-12-01#第一条")
    six = s.list_related("DAM#第六条")
    assert len(six["relations"]) == 1 and "made_on" not in six["relations"][0]


def test_a_relation_between_two_versions_of_an_article_keeps_its_direction(law_conn, load_dam, service):
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    load_dam(law_conn, "law_v2.txt", dt.date(2026, 5, 1))
    load.confirm(law_conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
    load.add_relation(law_conn, "amends", "DAM@2026-05-01#第六条", "DAM@2024-12-01#第六条")  # same words in both
    s = service(law_conn, dt.date(2026, 8, 1))
    old = s.list_related("DAM@2024-12-01#第六条")["relations"]
    assert [(r["direction"], r["target"]) for r in old] == [("incoming", "DAM@2026-05-01#第六条")]
    new = s.list_related("DAM@2026-05-01#第六条")["relations"]
    assert [(r["direction"], r["target"]) for r in new] == [("outgoing", "DAM@2024-12-01#第六条")]
    assert "made_on" not in old[0] and "made_on" not in new[0]


@pytest.fixture
def renumbered(law_conn, load_dam):
    """DAM in three confirmed versions; the third inserts 第四条 and renumbers every article after it."""
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    load_dam(law_conn, "law_v2.txt", dt.date(2026, 5, 1))
    load.confirm(law_conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
    load_dam(law_conn, "law_v3.txt", dt.date(2026, 11, 1))
    load.confirm(law_conn, "DAM", dt.date(2026, 11, 1), "librarian", effective_from=dt.date(2027, 1, 1))
    return law_conn


def test_versions_follow_renumbered_articles(renumbered, service):
    r = service(renumbered, dt.date(2027, 2, 1)).list_versions("DAM")
    assert r["versions"][2]["changes_from_previous"] == {
        "added": ["第四条"],
        "removed": [],
        "changed": [],
        "moved": [
            {"from": "第四条", "to": "第五条", "text_changed": False},
            {"from": "第五条", "to": "第六条", "text_changed": True},
            {"from": "第六条", "to": "第七条", "text_changed": False},
            {"from": "第六条之一", "to": "第七条之一", "text_changed": False},
            {"from": "第七条", "to": "第八条", "text_changed": True},
        ],
    }
    assert r["versions"][1]["changes_from_previous"]["moved"] == []


def test_newer_version_names_the_renumbered_article(renumbered, service):
    s = service(renumbered, dt.date(2026, 8, 1))
    assert s.read_provision("DAM#第四条")["superseded_by"] == {
        "version_date": "2026-11-01",
        "effective_from": "2027-01-01",
        "status_on_as_of": "not yet in force",
        "citation": "DAM@2026-11-01#第五条",
        "text_changed": False,
    }
    assert s.read_provision("DAM#第五条")["superseded_by"]["citation"] == "DAM@2026-11-01#第六条"
    assert s.read_provision("DAM#第五条")["superseded_by"]["text_changed"] is True
    # The oldest version points to the newest: its 第四条 was amended in 2026, then renumbered. The newest has not
    # started, but the version read is no longer in force either: its own status says so.
    assert s.read_provision("DAM@2024-12-01#第四条")["version"]["status_on_as_of"] == "superseded"
    assert s.read_provision("DAM@2024-12-01#第四条")["superseded_by"] == {
        "version_date": "2026-11-01",
        "effective_from": "2027-01-01",
        "status_on_as_of": "not yet in force",
        "citation": "DAM@2026-11-01#第五条",
        "text_changed": True,
    }
    assert s.read_provision("DAM#第一条")["superseded_by"]["text_changed"] is False


def test_links_follow_a_renumbered_article_while_its_wording_is_unchanged(renumbered, service):
    load.add_relation(renumbered, "cites", "DAM@2024-12-01#第六条", "DAM@2024-12-01#第一条")  # never reworded
    load.add_relation(renumbered, "cites", "DAM@2026-05-01#第五条", "DAM@2024-12-01#第一条")  # reworded in 2026-11
    s = service(renumbered, dt.date(2027, 2, 1))
    seven = s.list_related("DAM#第七条")
    assert [(r["target"], r["made_on"]) for r in seven["relations"]] == [
        ("DAM@2024-12-01#第一条", "DAM@2024-12-01#第六条")
    ]
    assert s.list_related("DAM#第六条")["relations"] == []
    # From the old article, the link made on it is its own.
    assert "made_on" not in s.list_related("DAM@2026-05-01#第五条")["relations"][0]


def test_numbers_match_however_written(svc):
    # The text says 三十日内; the index and the query are both normalised (citata.normalize).
    for q in ("三十日 移交", "30日 移交", "３０日 移交"):
        assert [h["citation"] for h in svc().search_provisions(q, match="all")["hits"]] == ["DAM@2024-12-01#第四条"], q
    # cjk_bigram keeps the bigram after a measure word: 日内 still finds 三十日内.
    assert [h["citation"] for h in svc().search_provisions("日内 移交", match="all")["hits"]] == [
        "DAM@2024-12-01#第四条"
    ]


def test_an_index_made_with_other_normalising_warns(law_conn, load_dam, service):
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    s = service(law_conn, dt.date(2025, 6, 1))
    assert "warnings" not in s.search_provisions("档案")
    law_conn.execute("UPDATE kb.search_doc SET normalized = 'zh/0' WHERE corpus_key = 'law'")
    assert "citata reindex" in service(law_conn, dt.date(2025, 6, 1)).search_provisions("档案")["warnings"][0]
    load.reindex(law_conn, "law")
    assert "warnings" not in service(law_conn, dt.date(2025, 6, 1)).search_provisions("档案")


def test_a_number_touching_characters_is_one_phrase():
    from citata.tokenize import tsquery_literal

    assert tsquery_literal([["30日 移交"]]) == "((('30' <-> '日') & ('移交')))"
    assert tsquery_literal([["第10条"]]) == "((('第' <-> '10' <-> '条')))"
    assert tsquery_literal([["档案10"]]) == "((('档案' <2> '10')))"


def test_contents_lists_what_is_in_force_and_readable(svc):
    r = svc().list_contents()
    corpora = {c["corpus_key"]: c for c in r["corpora"]}
    assert "restricted" not in corpora  # read rules apply
    dam = corpora["law"]["works"]
    assert [w["cite_key"] for w in dam] == ["DAM"]
    assert dam[0]["version_date"] == "2024-12-01" and dam[0]["effective_from"] == "2025-01-01"
    assert dam[0]["provisions"] > 0 and dam[0]["issuer"] == "测试机关"
    assert [w["cite_key"] for w in corpora["paper"]["works"]] == ["OB2025"]  # no dates: the latest version
    later = svc(as_of=dt.date(2026, 7, 1)).list_contents()
    assert {c["corpus_key"]: c for c in later["corpora"]}["law"]["works"][0]["version_date"] == "2026-05-01"
    early = svc(as_of=dt.date(2024, 1, 1)).list_contents()
    assert {c["corpus_key"]: c for c in early["corpora"]}["law"]["works"] == []  # nothing in force yet


def test_a_title_searches_its_work_first(svc):
    """The text of an act does not hold its own title: the other words are searched in the work the title names."""
    s = svc()
    for q in (
        "示例档案管理办法 开放格式",
        "《示例档案管理办法》开放格式",
        "示例档案管理办法，开放格式",
        "开放格式 示例档案管理办法？",
        "示例档案管理办法,开放格式",
        "DAM 开放格式",
        "(DAM): 开放格式",
    ):
        r = s.search_provisions(q)
        assert (r["match_mode"], r["hits"][0]["citation"], r["hits"][0]["match"]) == (
            "all",
            "DAM@2024-12-01#第六条",
            "title",
        ), q
    # a key that may be an ordinary word names its work only as it is written
    assert all(h["match"] != "title" for h in s.search_provisions("dam 开放格式")["hits"])
    # the version in force on the date, each provision once
    hits = svc(dt.date(2026, 8, 1)).search_provisions("示例档案管理办法 档案", limit=50)["hits"]
    cited = [h["citation"] for h in hits]
    assert cited[0].startswith("DAM@2026-05-01#") and len(cited) == len(set(cited))
    # several words make one name, in a spaced language too, whatever their punctuation
    r = s.search_provisions("A short paper: written for the tests, depth")
    assert r["hits"][0]["match"] == "title" and r["hits"][0]["citation"].startswith("OB2025@")


def test_a_title_alone_finds_its_work(svc):
    for q, work in (("示例仓储建筑设计标准", "WH1@"), ("示例仓储建筑设计标准 ？", "WH1@"), ("the OB2025", "OB2025@")):
        r = svc().search_provisions(q)
        assert r["hits"][0]["match"] == "title" and r["hits"][0]["citation"].startswith(work), q
    # its words are still searched for: not one provision in place of a list
    assert len(svc().search_provisions("示例仓储建筑设计标准")["hits"]) > 1


def test_two_titles(svc):
    s = svc()
    r = s.search_provisions("示例档案管理办法 示例仓储建筑设计标准 档案")
    assert {h["citation"].split("@")[0] for h in r["hits"] if h["match"] == "title"} >= {"DAM"}
    # only names: no provision stands in for a work that says nothing of the other
    r = s.search_provisions("OB2025 示例仓储建筑设计标准", match="all")
    assert r["hits"] == []


def test_a_title_keeps_filters_read_rules_and_the_fallback(svc):
    s = svc()
    assert s.search_provisions("示例档案管理办法 开放格式", corpus="std", match="all")["hits"] == []
    assert s.search_provisions("示例档案管理办法 开放格式", filters={"doc_type": "规程"})["hits"] == []
    assert all(h["match"] != "title" for h in s.search_provisions("内部示例规定 档案")["hits"])  # only 'legal' reads it
    assert svc(groups=("legal",)).search_provisions("内部示例规定 档案")["hits"][0]["citation"].startswith("SECRET@")
    # another word that its work lacks: any word, its work still first
    r = s.search_provisions("示例档案管理办法 开放格式 飞机")
    assert r["match_mode"] == "any" and r["hits"][0]["match"] == "title"
    assert s.search_provisions("示例档案管理办法 飞机", match="all")["hits"] == []
    # part of a title is not a name
    assert all(h["match"] != "title" for h in s.search_provisions("档案 格式")["hits"])


def test_a_shared_title_names_a_work_only_where_the_filters_leave_one(law_conn, load_dam, texts):
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1), issuer="甲")
    load.load_version(
        law_conn,
        "law",
        "DAM2",
        "示例档案管理办法",
        texts / "law_v1.txt",
        dt.date(2024, 12, 1),
        effective_from=dt.date(2025, 1, 1),
        issuer="乙",
    )
    for key in ("DAM", "DAM2"):
        load.confirm(law_conn, key, dt.date(2024, 12, 1), "librarian")
    s = Service(law_conn, Session(person="t", groups=(), session_id="s", as_of=dt.date(2025, 6, 30)))
    assert all(h["match"] != "title" for h in s.search_provisions("示例档案管理办法 开放格式")["hits"])
    hits = s.search_provisions("示例档案管理办法 开放格式", filters={"issuer": "乙"})["hits"]
    assert [(h["citation"], h["match"]) for h in hits] == [("DAM2@2024-12-01#第六条", "title")]


def test_the_longest_name_wins(law_conn, load_dam, texts):
    """A key as it is written before any name alike, and a longer name two works share before a shorter one."""
    law = (texts / "law_v1.txt", dt.date(2024, 12, 1))
    for key, title in (
        ("S1-11", "甲 规定"),
        ("S11-1", "乙 规定"),
        ("X3", "丙 规定 细则"),
        ("X4", "丙 规定 细则"),
        ("X5", "丙 规定"),
    ):
        load.load_version(law_conn, "law", key, title, *law, effective_from=dt.date(2025, 1, 1))
        load.confirm(law_conn, key, law[1], "librarian")
    s = Service(law_conn, Session(person="t", groups=(), session_id="s", as_of=dt.date(2025, 6, 30)))

    def first(q):
        return {h["citation"].split("@")[0] for h in s.search_provisions(q)["hits"] if h["match"] == "title"}

    assert first("S1-11 开放格式") == {"S1-11"} and first("S11-1 开放格式") == {"S11-1"}
    assert first("S111 开放格式") == set() and first("丙 规定 细则 开放格式") == set()
    assert first("丙 规定 开放格式") == {"X5"}


def test_names_of_a_work():
    from citata.service import _work_names

    law = {"title": "中华人民共和国示例法", "short": None, "cite_key": "示例法"}
    assert _work_names(law) == {"中华人民共和国示例法", "示例法"}
    assert _work_names({**law, "short": "WHO", "cite_key": "LAW"}) == {"中华人民共和国示例法", "示例法"}
    std = {"title": "示例准则第12号——仓库 盘点", "short": "盘点准则", "cite_key": "S12"}
    assert _work_names(std) == {"示例准则第12号仓库盘点", "盘点准则", "s12", "仓库盘点"}


def test_each_version_keeps_its_own_title_and_number(law_conn, service, texts):
    """An amendment renames the work: each version is shown under its own title and number, and either title finds it."""
    conn = law_conn
    for file, day, title, number in (
        ("law_v1.txt", dt.date(2024, 12, 1), "示例档案管理暂行办法", "示例〔2024〕1号"),
        ("law_v2.txt", dt.date(2026, 5, 1), "示例档案管理办法", None),
    ):
        load.load_version(conn, "law", "REN", title, texts / file, day, effective_from=day, doc_number=number)
        load.confirm(conn, "REN", day, "librarian")
    old, new = service(conn, dt.date(2025, 6, 30)), service(conn, dt.date(2026, 8, 1))
    named = [{k: s.read_provision("REN#第四条")["work"][k] for k in ("title", "doc_number")} for s in (old, new)]
    assert named == [
        {"title": "示例档案管理暂行办法", "doc_number": "示例〔2024〕1号"},
        {"title": "示例档案管理办法", "doc_number": None},
    ]
    versions = new.list_versions("REN")
    assert versions["work"]["title"] == "示例档案管理办法"
    assert old.list_versions("REN")["work"]["title"] == "示例档案管理暂行办法"
    assert [(v["title"], v["doc_number"]) for v in versions["versions"]] == [tuple(n.values()) for n in named]
    held = [w["title"] for c in old.list_contents()["corpora"] for w in c["works"] if w["cite_key"] == "REN"]
    assert held == ["示例档案管理暂行办法"]
    # by either title, on either day; a hit carries its version's title
    for s, title in ((old, named[0]["title"]), (new, named[1]["title"])):
        assert s.read_provision("《示例档案管理暂行办法》第四条")["citation"].startswith("REN@")
        hits = s.search_provisions("示例档案管理暂行办法 移交")["hits"]
        assert hits and {h["title"] for h in hits if h["citation"].startswith("REN@")} == {title}


def test_a_name_goes_to_the_work_that_has_it_now(law_conn, service, texts):
    """A renamed work's former title now belongs to another work: the name finds that one, the key still finds both."""
    for key, title, file, day in (
        ("A", "示例管理办法", "law_v1.txt", dt.date(2024, 12, 1)),
        ("A", "示例管理条例", "law_v2.txt", dt.date(2026, 5, 1)),
        ("B", "示例管理办法", "law_v1.txt", dt.date(2026, 6, 1)),
    ):
        load.load_version(law_conn, "law", key, title, texts / file, day, effective_from=day)
        load.confirm(law_conn, key, day, "librarian")
    new, old = service(law_conn, dt.date(2026, 8, 1)), service(law_conn, dt.date(2025, 6, 30))
    assert new.read_provision("《示例管理办法》第四条")["citation"].startswith("B@")
    assert new.read_provision("《示例管理条例》第四条")["citation"].startswith("A@")
    assert new.search_provisions("示例管理办法 移交")["hits"][0]["citation"].startswith("B@")
    assert old.read_provision("《示例管理办法》第四条")["citation"].startswith("A@")  # B is not in force yet
    between = service(law_conn, dt.date(2026, 5, 15))  # A has its new title, and B is still to come
    assert between.read_provision("《示例管理办法》第四条")["citation"].startswith("A@")
    # a draft takes no name from a published work, and is not found by its own
    for key, title in (("C", "示例管理条例"), ("D", "示例草案办法")):
        load.load_version(law_conn, "law", key, title, texts / "law_v1.txt", dt.date(2026, 7, 1))
    assert new.read_provision("《示例管理条例》第四条")["citation"].startswith("A@")
    with pytest.raises(NotFound, match="no work"):
        new.read_provision("《示例草案办法》第四条")


def test_title_and_number_can_be_corrected_until_confirmed(law_conn, service, load_dam):
    day = dt.date(2024, 12, 1)
    load_dam(law_conn, effective_from=day)
    load.confirm(law_conn, "DAM", day, "librarian", title="更正后的示例办法", doc_number="示例〔2024〕2号")
    s = service(law_conn, dt.date(2025, 6, 30))
    assert s.read_provision("DAM#第四条")["work"]["doc_number"] == "示例〔2024〕2号"
    assert s.read_provision("《更正后的示例办法》第四条")["work"]["title"] == "更正后的示例办法"
    with pytest.raises(NotFound):  # the title it was loaded with was never published
        s.read_provision("《示例档案管理办法》第四条")
    later = dt.date(2026, 5, 1)
    load_dam(law_conn, "law_v2.txt", later, effective_from=later, doc_number="示例〔2024〕2号")
    load.confirm(law_conn, "DAM", later, "librarian", doc_number="")  # the earlier version's, given by mistake
    assert service(law_conn, later).read_provision("DAM#第四条")["work"]["doc_number"] is None
    with pytest.raises(psycopg.errors.RestrictViolation):
        law_conn.execute("UPDATE kb.version SET title = 'x'")


def test_a_quotation_folds_width_but_not_numbers_written_otherwise():
    from citata.service import _quote_form

    assert _quote_form("三十日内，经办人员（一）１０") == _quote_form("三十日内,经办人员 (一)10")
    assert _quote_form("10⁵次") != _quote_form("105次")  # NFKC would make these the same
    assert _quote_form("①") != _quote_form("1")


def test_compound_variants_stop_at_the_cap():
    # a pasted paragraph is one word: 30 listed terms inside it must not multiply into 2**30 forms
    pairs = [(chr(0x4E00 + 2 * i) * 2, chr(0x4E01 + 2 * i) * 2) for i in range(30)]
    syn = {a: [b] for a, b in pairs} | {b: [a] for a, b in pairs}
    word = "".join(a for a, _ in pairs)
    forms = fts._variants([word], sorted(syn, key=len, reverse=True), syn)
    assert len(forms) == fts.MAX_VARIANTS and forms[0] == word and len(set(forms)) == len(forms)
    # whole-word synonyms beyond the cap are all kept, with no variants added
    many = [word, *(f"同义{i}" for i in range(20))]
    assert fts._variants(many, sorted(syn, key=len, reverse=True), syn) == many


# ----------------------------------------------------------------------------------------------- evidence for agents


def test_provisions_come_ready_to_cite(svc):
    """read_provision, its neighbours and search hits carry the citation as a reader writes it and the text's hash, so an
    answer can cite exactly what was read."""
    s = svc()
    r = s.read_provision("DAM#第三条第二款", context=1)
    assert r["cite_as"] == "《示例档案管理办法》（2024-12-01）第三条第二款"
    assert r["text_hash"] == hashlib.sha256(r["text"].encode()).hexdigest()
    assert all(n["text_hash"] == hashlib.sha256(n["text"].encode()).hexdigest() for n in r["context"])
    hit = s.search_provisions("移交 档案管理人员")["hits"][0]
    assert hit["cite_as"].startswith("《示例档案管理办法》（2024-12-01）第")
    got = s.read_provision(hit["citation"])
    assert hit["text_hash"] == got["text_hash"]
    # a short provision comes whole, so it can be quoted; the snippet is never more than a part
    assert hit["text"] == got["text"]


def test_a_long_provision_hit_has_no_text(svc, monkeypatch):
    monkeypatch.setattr("citata.service.WHOLE", 10)
    hit = svc().search_provisions("移交 档案管理人员")["hits"][0]
    assert "text" not in hit and hit["snippet"] and hit["text_hash"]


def test_cite_as_outside_chinese():
    assert _cite_as("en", "Code", dt.date(2025, 1, 1), "16.04.010") == "Code (2025-01-01), 16.04.010"
    assert _cite_as("en", "Paper", dt.date(2025, 1, 1), "Method/Data") == "Paper (2025-01-01), Method › Data"
    assert _cite_as("zh", "法", dt.date(2025, 1, 1), "第十条", ["第二款"]) == "《法》（2025-01-01）第十条第二款"


def test_check_quotes_checks_an_answer_at_once(svc):
    s = svc(dt.date(2025, 6, 30))
    r = s.check_quotes([("DAM#第三条第二款", "遵守 保密纪律"), ("DAM#第四条", None)])
    assert r["all_pass"] is True and r["as_of"] == "2025-06-30"
    assert [c["ref"] for c in r["checks"]] == ["DAM#第三条第二款", "DAM#第四条"]
    assert r["checks"][0]["citation"] == "DAM@2024-12-01#第三条" and r["checks"][0]["in_force_on"] is True
    # one quotation not found, one reference that does not resolve, one version no longer in force: not all pass
    assert s.check_quotes([("DAM#第三条", "不存在")])["all_pass"] is False
    bad = s.check_quotes([("DAM#第九十条", "档案")])
    assert bad["all_pass"] is False and bad["checks"][0]["resolves"] is False
    later = svc(dt.date(2026, 8, 1)).check_quotes([("DAM@2024-12-01#第四条", "三十日")])
    assert later["checks"][0]["quote_found"] is True and later["checks"][0]["in_force_on"] is False
    assert later["all_pass"] is False


def test_check_quotes_limits(svc):
    with pytest.raises(InvalidArgument):
        svc().check_quotes([])
    with pytest.raises(InvalidArgument):
        svc().check_quotes([("DAM#第一条", None)] * (MAX_CHECKS + 1))
