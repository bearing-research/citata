"""expand_question: words from provisions the caller has judged useful, and the provisions those words find."""

import datetime as dt

import pytest

from citata import expand, load
from citata import search as fts
from citata.db import connect
from citata.service import InvalidArgument, NotFound


@pytest.fixture
def svc(kb, service):
    return service(kb, dt.date(2025, 6, 30))


def test_sentences_split_at_cjk_and_latin_ends():
    assert expand.sentences("甲应当移交。乙应当签字；丙\n丁") == ["甲应当移交", "乙应当签字", "丙", "丁"]
    assert expand.sentences("Depth rises. Spreads narrow; fine.") == ["Depth rises.", "Spreads narrow;", "fine."]


def test_eligible_tokens_lead_somewhere():
    assert expand.eligible("移交") and expand.eligible("permit")
    assert not expand.eligible("档") and not expand.eligible("30") and not expand.eligible("—")


def test_rare_words_near_the_question_rank_first():
    seeds = [[["a", "x", "q"], ["b", "y"]]]
    df = {"a": 2, "b": 2, "x": 50, "y": 2, "q": 5}
    terms = expand.choose(seeds, ["q"], 100, df, 10)
    # a and b are equally rare, but a sits in a sentence sharing a word with the question
    assert [t.token for t in terms][:2] == ["a", "b"]
    assert "q" not in [t.token for t in terms]  # the question's own words are what search already did
    assert [t.token for t in terms][-1] == "x"  # common words come last
    assert expand.choose(seeds, ["q"], 100, df, 1) == terms[:1]


def test_a_word_no_provision_holds_is_never_chosen():
    assert expand.choose([[["a", "b"]]], [], 10, {"a": 0, "b": 1}, 10)[0].token == "b"
    assert len(expand.choose([[["a", "b"]]], [], 10, {"a": 0, "b": 1}, 10)) == 1


def test_interleave_takes_each_list_in_turn():
    assert expand.interleave([[1, 2, 3], [2, 4], [5]], {3}, 10) == [(1, 0), (2, 1), (5, 2), (4, 1)]
    assert expand.interleave([[1, 2, 3], [2, 4], [5]], set(), 2) == [(1, 0), (2, 1)]
    assert expand.interleave([], set(), 5) == []


def test_expansion_finds_the_next_article(svc):
    q = "经办人员多久内要交档案"
    # Keywords from the question find the deadline (第四条), not the list that goes with the handover (第五条).
    assert [h["citation"] for h in svc.search_provisions("经办人员 档案")["hits"]] == ["DAM@2024-12-01#第四条"]
    r = svc.expand_question(["DAM#第四条"], q)
    assert r["seeds"] == ["DAM@2024-12-01#第四条"]
    cites = [h["citation"] for h in r["hits"]]
    assert "DAM@2024-12-01#第五条" in cites and "DAM@2024-12-01#第四条" not in cites
    hit = r["hits"][cites.index("DAM@2024-12-01#第五条")]
    assert hit["match"] == "expansion" and hit["via"] == {"term": "移交", "seed": "DAM@2024-12-01#第四条"}
    terms = [t["term"] for t in r["terms"]]
    assert "移交" in terms and "人员" not in terms  # 人员 is a token of the question
    assert all(t["seed"] == "DAM@2024-12-01#第四条" and t["df"] > 0 for t in r["terms"])
    priorities = [t["priority"] for t in r["terms"]]
    assert priorities == sorted(priorities, reverse=True)


def test_expansion_leaves_out_what_was_seen(svc):
    r = svc.expand_question(["DAM#第四条"], "经办人员多久内要交档案", exclude=["DAM#第五条", "DAM#第九十条"])
    assert "DAM@2024-12-01#第五条" not in [h["citation"] for h in r["hits"]]


def test_expansion_answers_for_the_session_date(kb, service):
    r = service(kb, dt.date(2026, 8, 1)).expand_question(["DAM@2024-12-01#第四条"], "经办人员多久内要交档案")
    assert "DAM@2026-05-01#第五条" in [h["citation"] for h in r["hits"]]
    assert all("@2026-05-01#" in h["citation"] for h in r["hits"])


def test_expansion_limits(svc):
    r = svc.expand_question(["DAM#第四条"], "经办人员多久内要交档案", limit=1, terms=2)
    assert len(r["hits"]) == 1 and len(r["terms"]) <= 2


def test_expansion_on_a_stemming_configuration(svc):
    r = svc.expand_question(["OB2025#Methods/Sample"], "how many days")
    assert r["seeds"] and all(t["term"] != "day" for t in r["terms"])  # "days" is stemmed to the question's "day"


def test_expansion_errors(svc, kb, service):
    with pytest.raises(InvalidArgument):
        svc.expand_question([], "q")
    with pytest.raises(NotFound):
        svc.expand_question(["DAM"], "q")  # a work, not a provision
    with pytest.raises(InvalidArgument):
        svc.expand_question(["DAM#第一条"] * 11, "q")
    with pytest.raises(NotFound):
        svc.expand_question(["SECRET#第四条"], "q")  # a corpus this session may not read


def test_expansion_is_logged(kb, service):
    s = service(kb, dt.date(2025, 6, 30), session_id="exp1")
    s.expand_question(["DAM#第四条"], "经办人员多久内要交档案")
    row = s.conn.execute("SELECT detail FROM kb.access_log WHERE session_id = 'exp1' AND action = 'expand'").fetchone()
    assert row["detail"]["seeds"] == ["DAM@2024-12-01#第四条"]


def test_numbers_cited_in_text():
    t = "第二百一十一条　单位犯本节第二百零一条、第二百零三条规定之罪的，依照《示例法》第二十条和企业法第十条办理。"
    assert expand.mentions(t, "第二百零一条") == [t.index("第二百零一条")]
    assert expand.mentions(t, "第二百一十一条") == []  # the text's own label
    assert expand.mentions(t, "第十条") == [t.index("第十条")]  # not inside 第二百一十一条
    assert expand.mentions("见第六条之一。", "第六条") == []
    assert expand.mentions("见3.1.2。", "3.1") == []
    assert expand.cited_title(t, t.index("第二十条")) == "示例法"
    assert expand.cited_title(t, t.index("第十条"), {"企业法"}) == "企业法"
    assert expand.cited_title(t, t.index("第二百零一条"), {"企业法"}) is None
    assert expand.citations(t) == ["第二百一十一条", "第二百零一条", "第二百零三条", "第二十条", "第十条"]
    assert expand.numbered("第五条") and expand.numbered("3.1.2") and not expand.numbered("Methods/Sample")


REFS = """示例引用办法

第一条　档案移交按照本办法第三条办理。

第二条　违反本办法第一条规定的，责令改正。

第三条　移交时应当填写清单。

第四条　电子档案依照《示例档案管理办法》第六条保存。
"""


@pytest.fixture
def refs(law_conn, load_dam, tmp_path, service):
    """The test regulation DAM and a second work REF that cites itself and DAM by number."""
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    f = tmp_path / "refs.txt"
    f.write_text(REFS, encoding="utf-8")
    load.load_version(
        law_conn, "law", "REF", "示例引用办法", f, dt.date(2025, 1, 1), effective_from=dt.date(2025, 1, 1)
    )
    load.confirm(law_conn, "REF", dt.date(2025, 1, 1), "librarian")
    return service(law_conn, dt.date(2025, 6, 30))


def test_references_in_both_directions(refs):
    r = refs.expand_question(["REF#第一条"], "移交")
    got = {h["citation"]: h["via"]["reference"] for h in r["references"]}
    assert got == {"REF@2025-01-01#第三条": "cites", "REF@2025-01-01#第二条": "cited_by"}
    assert all(h["match"] == "reference" for h in r["references"])


def test_references_across_works_by_title(refs):
    r = refs.expand_question(["REF#第四条"], "电子档案")
    assert [(h["citation"], h["via"]["reference"]) for h in r["references"]] == [("DAM@2024-12-01#第六条", "cites")]
    # and back: DAM's 第六条 is cited by REF's 第四条, which names DAM by its title
    r = refs.expand_question(["DAM#第六条"], "电子档案")
    assert ("REF@2025-01-01#第四条", "cited_by") in [(h["citation"], h["via"]["reference"]) for h in r["references"]]


def test_excluded_references_are_left_out(refs):
    r = refs.expand_question(["REF#第一条"], "移交", exclude=["REF#第三条"])
    assert [h["citation"] for h in r["references"]] == ["REF@2025-01-01#第二条"]


def test_numbers_written_in_digits_are_followed(law_conn, load_dam, tmp_path, service):
    load_dam(law_conn, effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    f = tmp_path / "digits.txt"
    f.write_text(
        "示例数字办法\n\n第一条　移交按照第3条办理。\n\n第二条　违反第1条的，责令改正。\n\n第三条　填写清单。\n",
        "utf-8",
    )
    load.load_version(
        law_conn, "law", "DIG", "示例数字办法", f, dt.date(2025, 1, 1), effective_from=dt.date(2025, 1, 1)
    )
    load.confirm(law_conn, "DIG", dt.date(2025, 1, 1), "librarian")
    r = service(law_conn, dt.date(2025, 6, 30)).expand_question(["DIG#第一条"], "移交")
    got = {h["citation"]: h["via"]["reference"] for h in r["references"]}
    assert got == {"DIG@2025-01-01#第三条": "cites", "DIG@2025-01-01#第二条": "cited_by"}


def test_digit_forms_and_lone_integers():
    assert expand.digit_form("第二十八条") == "第28条" and expand.digit_form("第六条之一") == "第6条之一"
    assert expand.digit_form("3.1.2") is None
    assert not expand.numbered("3") and expand.numbered("51-50-0107") and expand.numbered("16.04.010")
    assert expand.citations("见3日内与3.1.2") == ["3.1.2"]


def test_a_seed_with_a_pinpoint_it_lacks_is_refused(svc):
    with pytest.raises(NotFound):
        svc.expand_question(["DAM#第四条第九款"], "q")
    assert svc.expand_question(["DAM#第三条第二款"], "档案")["seeds"] == ["DAM@2024-12-01#第三条"]


def test_references_are_not_repeated_among_the_hits(refs):
    r = refs.expand_question(["REF#第一条"], "档案")
    refs_ = {h["citation"] for h in r["references"]}
    assert refs_ and not refs_ & {h["citation"] for h in r["hits"]}


def test_a_token_is_searched_as_it_was_counted(kb):
    """Each token of a provision finds as many provisions as doc_freq counted for it: searched as the index holds
    it, not stemmed or widened with synonyms again."""
    with connect(kb) as conn:
        cur = conn.cursor()
        on = dt.date(2025, 6, 30)
        for corpus, tok, lang, text in (
            ("paper", "pg:english", "en", "Order books record resting limit orders; spreads narrow when depth rises."),
            ("law", "cjk_bigram", "zh", "电子档案应当以开放格式保存，并记录其哈希值。"),
        ):
            tokens = sorted({t for s in fts.text_tokens(cur, tok, lang, [text]) for t in s})
            _, df = fts.doc_freq(cur, corpus, tok, on, tokens)
            assert any(df.values())
            for t in tokens:
                assert len(fts.token_search(cur, corpus, tok, t, on, 100)) == df[t], t


def test_a_list_of_numbers_after_a_title_names_that_work():
    t = "依照《证券法》第二十条、第二十一条和本法第三条，以及民法典第一百四十三条办理。"
    assert expand.cited_title(t, t.index("第二十一条")) == "证券法"
    assert expand.cited_title(t, t.index("第三条")) is None  # 本法: the same work
    assert expand.cited_title(t, t.index("第一百四十三条")) == expand.UNKNOWN  # a title not held
    assert expand.cited_title(t, t.index("第一百四十三条"), {"民法典"}) == "民法典"
    assert expand.numbered("A.0.1") and expand.mentions("见附录A.0.1。", "A.0.1") == [3]


def test_a_seed_given_twice_counts_once(svc):
    once = svc.expand_question(["DAM#第四条"], "经办人员多久内要交档案")
    twice = svc.expand_question(["DAM#第四条", "DAM@2024-12-01#第四条"], "经办人员多久内要交档案")
    assert twice["seeds"] == once["seeds"] and twice["terms"] == once["terms"]


def test_a_number_after_a_title_not_held_is_not_followed(law_conn, load_dam, tmp_path, service):
    f = tmp_path / "other.txt"
    f.write_text("示例他法办法\n\n第一条　依照民法典第二条、第三条办理。\n\n第二条　甲。\n\n第三条　乙。\n", "utf-8")
    load.load_version(
        law_conn, "law", "OTH", "示例他法办法", f, dt.date(2025, 1, 1), effective_from=dt.date(2025, 1, 1)
    )
    load.confirm(law_conn, "OTH", dt.date(2025, 1, 1), "librarian")
    assert service(law_conn, dt.date(2025, 6, 30)).expand_question(["OTH#第一条"], "甲")["references"] == []


def test_a_title_inside_a_longer_title_is_not_taken_for_it():
    t = "依照社会保险法第十条和保险法第十一条办理。"
    assert expand.cited_title(t, t.index("第十条"), {"保险法"}) == expand.UNKNOWN
    assert expand.cited_title(t, t.index("第十一条"), {"保险法"}) == "保险法"


def test_that_law_is_not_the_same_work():
    t = "《证券法》另有规定的，适用该法第八十条。"
    assert expand.cited_title(t, t.index("第八十条")) == expand.UNKNOWN


def test_a_new_clause_does_not_carry_the_title():
    t = "违反《会计法》第四十二条，第十条另有规定的除外。"
    assert expand.cited_title(t, t.index("第十条")) is None


def test_numbers_that_are_not_provisions():
    assert expand.mentions("应符合表3.1的规定", "3.1") == []
    assert expand.mentions("取3.1倍", "3.1") == []
    assert expand.mentions("按3.1节执行", "3.1") == [1]
    assert not expand.numbered("2024-01-15")
    assert expand.digit_forms("第二十八条") == ["第二十八条", "第28条", "第２８条"]


def test_full_width_digits_are_followed(law_conn, load_dam, tmp_path, service):
    f = tmp_path / "wide.txt"
    f.write_text("示例全角办法\n\n第一条　填写清单。\n\n第二条　违反第１条的，责令改正。\n", "utf-8")
    load.load_version(
        law_conn, "law", "WID", "示例全角办法", f, dt.date(2025, 1, 1), effective_from=dt.date(2025, 1, 1)
    )
    load.confirm(law_conn, "WID", dt.date(2025, 1, 1), "librarian")
    r = service(law_conn, dt.date(2025, 6, 30)).expand_question(["WID#第一条"], "清单")
    assert [(h["citation"], h["via"]["reference"]) for h in r["references"]] == [("WID@2025-01-01#第二条", "cited_by")]


def test_a_long_question_leaves_the_seed_terms(svc):
    q = "经办人员多久内要交档案" + "".join(chr(0x4E00 + i) for i in range(0, 6000, 2))
    assert "移交" in [t["term"] for t in svc.expand_question(["DAM#第四条"], q)["terms"]]
