import datetime as dt

import pytest

from citata.cite import parse
from citata.tokenize import runs, tsquery_literal, tsvector_literal


@pytest.mark.parametrize("text,work,title,date,path", [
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
])
def test_parse(text, work, title, date, path):
    c = parse(text)
    assert c is not None
    assert (c.work, c.title, c.version_date, c.path) == (work, title, date, path)


@pytest.mark.parametrize("text", ["电子档案 保存", "档案", "", "DAM@2024-13-01#第一条"])
def test_not_a_citation(text):
    assert parse(text) is None


def test_bigrams():
    assert runs("电子档案 GB50016", "cjk_bigram") == [["电子", "子档", "档案"], ["gb50016"]]
    assert runs("税", "cjk_bigram") == [["税"]]
    assert runs("电子 order books", "simple") == [["order"], ["books"]]


def test_tsquery_quotes_and_synonyms():
    q = tsquery_literal([["电子档案", "数字档案"], ["o'brien"]], "cjk_bigram")
    assert q is not None
    assert "'数字' <-> '字档'" in q and "'o''brien'" in q and " & " in q


def test_tsvector_weights():
    v = tsvector_literal([("A", "总则"), ("D", "档案")], "cjk_bigram")
    assert "'总则':1A" in v and "'档案':4D" in v
