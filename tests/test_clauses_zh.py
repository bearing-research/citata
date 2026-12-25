"""The clauses_zh profile: an exchange's rules, 章 and 节 as headings, decimal clauses as provisions."""

import pytest

from citata.split import get_profile, split


@pytest.fixture
def rules(texts):
    return (texts / "exchange_rules.txt").read_text()


def test_splits_into_clauses(rules):
    r = split(rules, "clauses_zh")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["1.1", "1.2", "2.1.1", "2.1.2", "2.2.1", "2.2.2"]
    assert "".join(s.raw for s in r.segments) == rules
    by = {p.path: p for p in r.provisions}
    assert by["1.1"].heading_path == "第一章 总则"
    assert by["2.2.1"].heading_path == "第二章 退市与风险警示 / 第二节 其他风险警示"
    assert by["1.2"].body.endswith("0.5%的股东也应当遵守。")
    assert by["2.1.1"].body.endswith("2.2.1条处理。")  # a cross-reference wrapped to the start of a line
    assert by["1.2"].wording.startswith("本规则适用于")


@pytest.mark.parametrize(
    "old, new, problem",
    [
        ("2.1.2\t公司", "2.1.3\t公司", "2.1.3 where clause 2.1.2 was due"),
        ("2.2.2 本规则", "2.2.1 本规则", "2.2.1 where clause 2.2.2 was due"),
        ("2.1.2\t公司", "3.1.2 公司", "3.1.2 where clause 2.1.2 was due"),
        ("2.2.2 本规则", "2.2 本规则", "2.2 where clause 2.2.2 was due"),
        ("2.2.2 本规则", "2.2.2条本规则", "2.2.2 where clause 2.2.2 was due"),
        ("第二节  其他风险警示\n", "第三节  其他风险警示\n", "number 2 was due"),
        ("第一节  一般规定\n", "第一节  一般规定\n本节另有说明。\n", "text under heading 第一节 一般规定"),
        ("第二节  其他风险警示\n", "第二节  其他警示\n", "table of contents"),
        ("2.1.1 公司出现本规则规定情形的，依照第\n2.2.1条处理。\n2.1.2\t公司应当及时披露。\n", "", "has no clauses"),
    ],
)
def test_refuses(rules, old, new, problem):
    assert old in rules
    r = split(rules.replace(old, new), "clauses_zh")
    assert any(problem in p for p in r.problems), r.problems


def test_a_clause_may_open_with_a_word_that_follows_cross_references(rules):
    r = split(rules.replace("2.2.2 本规则", "2.2.2 与关联人交易的，本规则"), "clauses_zh")
    assert r.ok, r.problems
    assert r.provisions[-1].path == "2.2.2" and r.provisions[-1].body.startswith("2.2.2 与关联人")


def test_an_annex_is_not_the_last_clause(rules):
    text = rules + "附件一\n董事声明及承诺书\n一、本人声明如下事项。\n附件二\n其他。\n"
    r = split(text, "clauses_zh")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions[-3:]] == ["2.2.2", "附件一", "附件二"]
    assert r.provisions[-3].body == "2.2.2 本规则由本所负责解释。"
    assert "".join(s.raw for s in r.segments) == text


def test_no_clauses():
    assert not split("第一条 总则。\n", "clauses_zh").ok


def test_pinpoint(rules):
    p = get_profile("clauses_zh")
    body = next(x.body for x in split(rules, "clauses_zh").provisions if x.path == "2.2.1")
    assert p.pinpoint(body, ["第一款", "第一项"]) == "（一）资金被占用；"
    assert p.pinpoint(body, ["第二项"]) == "（二）违规对外担保：\n1.余额达到净资产5%；\n2.金额超过1000万元。"
    assert p.pinpoint(body, ["第二款"]) == "公司应当在5日内披露。"
    assert p.pinpoint(body, ["第三款"]) is None
