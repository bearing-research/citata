import datetime as dt

import pytest

from citata.cite import parse
from citata.tokenize import runs, tsquery_literal, tsvector_literal


@pytest.mark.parametrize(
    "text,work,title,date,path",
    [
        ("DAM@2024-12-01#第三条", "DAM", None, dt.date(2024, 12, 1), ["第三条"]),
        ("DAM#第三条/第二款", "DAM", None, None, ["第三条", "第二款"]),
        ("DAM#第3条", "DAM", None, None, ["第三条"]),
        ("DAM@2024-12-01", "DAM", None, dt.date(2024, 12, 1), []),
        ("《示例档案管理办法》第三条第二款第一项", None, "示例档案管理办法", None, ["第三条", "第二款", "第一项"]),
        ("《示例档案管理办法》第6条之一", None, "示例档案管理办法", None, ["第六条之一"]),
        ("示例档案管理办法第18条", None, "示例档案管理办法", None, ["第十八条"]),
        ("WH1 3.1.2", "WH1", None, None, ["3.1.2"]),
        ("《示例仓储建筑设计标准》第3.1.2条第2款", None, "示例仓储建筑设计标准", None, ["3.1.2", "第二款"]),
        ("OB2025#Methods/Sample", "OB2025", None, None, ["Methods", "Sample"]),
        ("《示例档案管理办法》", None, "示例档案管理办法", None, []),
    ],
)
def test_parse(text, work, title, date, path):
    c = parse(text)
    assert c is not None
    assert (c.work, c.title, c.version_date, c.path) == (work, title, date, path)


@pytest.mark.parametrize("text", ["电子档案 保存", "档案", "", "DAM@2024-13-01#第一条"])
def test_not_a_citation(text):
    assert parse(text) is None


def test_bigrams():
    assert runs("电子档案 GB50016") == [["电子", "子档", "档案"], ["gb50016"]]
    assert runs("税") == [["税"]]
    # 〇 and ideographs beyond the basic block (extension B, U+20000 onward) stay inside their run.
    assert runs("二〇二〇年") == [["二〇", "〇二", "二〇", "〇年"]]
    assert runs("\U00020000字") == [["\U00020000字"]]


def test_tsquery_quotes_and_synonyms():
    q = tsquery_literal([["电子档案", "数字档案"], ["o'brien"]])
    assert q is not None
    assert "'数字' <-> '字档'" in q and "'o''brien'" in q and " & " in q


def test_tsvector_weights():
    v = tsvector_literal([("A", "总则"), ("D", "档案")])
    assert "'总则':1A" in v and "'档案':4D" in v


def test_pdb_sql():
    # Pins the SQL sent to ParadeDB; CI runs it for real (tests/test_pg_search.py).
    from citata.search import JIEBA_QUERY, pdb_sql

    sql, params = pdb_sql([["电子档案", "数字档案"], ["保存"]], "law", "pdb:jieba", "2025-01-01", {"work": "DAM"}, 10)
    assert sql is not None and params is not None
    assert f"s.body &&& %(t0_1)s::{JIEBA_QUERY}" in sql
    assert "pdb.score(s.provision_id)" in sql and "w.cite_key = %(work)s" in sql
    assert params["t0_1"] == "数字档案" and params["t1_0"] == "保存"
    sql, _ = pdb_sql([["depth"]], "p", "pdb:icu", "2025-01-01", {}, 10)
    assert sql is not None and "s.body::pdb.alias('body_icu') &&& %(t0_0)s" in sql
    assert pdb_sql([], "law", "pdb:jieba", "2025-01-01", {}, 10) == (None, None)
    # Punctuation alone has no tokens: it is left out, as the other backends leave it out.
    sql, params = pdb_sql([["档案"], ["—"]], "law", "pdb:jieba", "2025-01-01", {}, 10)
    assert sql is not None and params is not None and "t1_0" not in params and "%(t1_0)s" not in sql
    assert pdb_sql([["—"]], "law", "pdb:jieba", "2025-01-01", {}, 10) == (None, None)
    # Any word: the words are joined with OR inside one bracket, so the corpus and the filters still bind them all.
    sql, _ = pdb_sql([["档案"], ["保存"]], "law", "pdb:jieba", "2025-01-01", {"work": "DAM"}, 10, match="any")
    assert sql is not None
    where = " ".join(sql.split("WHERE", 1)[1].split("ORDER BY")[0].split())
    assert where.startswith("s.corpus_key = %(c)s AND ((") and where.endswith(")) AND w.cite_key = %(work)s")
    assert ") OR (" in where and "|||" in where
    with pytest.raises(ValueError):
        pdb_sql([["x"]], "p", "pdb:x');drop", "2025-01-01", {}, 10)


def test_only_legal_components_are_rewritten():
    for ref, path in [
        ("DAM@2024-12-01#第1条", ["第一条"]),
        ("DAM#第2条之1第3款", ["第二条之一", "第三款"]),
        ("PAPER#第1章 Results/Method", ["第1章 Results", "Method"]),
    ]:
        c = parse(ref)
        assert c is not None and c.path == path and c.strict


@pytest.mark.parametrize("ref", ["第0条", "DAM#第00款", "《法》第0条", "某某法第0条", "DAM#第100000000条"])
def test_numbers_no_article_has_do_not_crash(ref):
    parse(ref)  # parses or not, but never raises
