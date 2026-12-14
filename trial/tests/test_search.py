import re
from dataclasses import replace

from citata_trial import web

DAM4 = "DAM@2024-01-01#第四条"


def search(c, text, question=""):
    r = c.post("/search", data={"text": text, "question": question})
    assert r.status_code == 200, r.text
    m = re.search(r"/q/(\d+)/search", r.text)
    assert m, r.text
    return int(m.group(1)), r.text


def test_search_shows_hits_and_judging(signed_in, grab):
    c = signed_in()
    qid, page = search(c, "档案 移交", "档案多久要移交？")
    assert "示例档案管理办法 第四条" in page and f'data-citation="{DAM4}"' in page
    source = grab(r'data-kind="hit" data-source="(\d+)" data-citation="' + re.escape(DAM4), page)
    r = c.post(
        "/judge",
        data={"question_id": qid, "kind": "hit", "source_id": source, "citation": DAM4, "label": "yes"},
    )
    assert r.json() == {"grade": 2}
    assert 'aria-pressed="true">能回答' in c.get(f"/q/{qid}").text
    r = c.post("/judge", data={"question_id": qid, "kind": "hit", "source_id": source, "citation": DAM4, "label": ""})
    assert r.json() == {"grade": None}


def modes(conn, qid) -> list[tuple]:
    rows = conn.execute(
        "SELECT match_mode, truncated FROM trial.query WHERE question_id = %s ORDER BY query_id", (qid,)
    )
    return [(r["match_mode"], r["truncated"]) for r in rows]


def test_a_search_says_when_there_are_more_hits(signed_in, trial_conn, monkeypatch, grab):
    from citata_trial import export

    c = signed_in()
    qid, page = search(c, "档案 移交")
    assert "还有更多" not in page  # every hit is shown
    monkeypatch.setattr(web, "SEARCH_LIMIT", 1)
    page = c.post(f"/q/{qid}/search", data={"text": "档案"}).text
    more = "只显示最相关的 1 条，还有更多；加一个条文里会出现的关键词，可以缩小范围。"
    assert page.count(more) == 1  # under this search, not the first
    assert modes(trial_conn, qid) == [("all", False), ("all", True)]
    for source, citation in re.findall(r'data-kind="hit" data-source="(\d+)" data-citation="([^"]+)"', page):
        c.post(
            "/judge",
            data={"question_id": qid, "kind": "hit", "source_id": source, "citation": citation, "label": "yes"},
        )
    rows = [r.split("\t") for r in export.export(trial_conn)["judgments.tsv"].splitlines()]
    at = rows[0].index("truncated")
    assert {(r[1], r[at]) for r in rows[1:]} == {("档案 移交", "0"), ("档案", "1")}


def test_more_hits_of_any_word(signed_in, trial_conn, monkeypatch):
    """A search that fell back to any of its words would only widen with another word, so it is not suggested."""
    monkeypatch.setattr(web, "SEARCH_LIMIT", 1)
    qid, page = search(signed_in(), "档案 完全无关的词")
    assert modes(trial_conn, qid) == [("any", True)]
    assert "只显示最相关的 1 条，还有更多；换更准确的词再搜一次。" in page and "可以缩小范围" not in page


def test_more_hits_in_english(settings, signed_in, monkeypatch):
    monkeypatch.setattr(web, "SEARCH_LIMIT", 1)
    c = signed_in(settings=replace(settings, lang="en"))
    _, page = search(c, "档案")
    assert "Only the 1 best matches are shown; there are more. Adding a word you expect" in page
    _, page = search(c, "档案 完全无关的词")
    assert "Only the 1 best matches are shown; there are more. Try more exact words." in page


def test_judging_a_citation_not_shown_is_refused(signed_in, grab):
    c = signed_in()
    qid, page = search(c, "档案 移交")
    source = grab(r'data-kind="hit" data-source="(\d+)"', page)
    r = c.post(
        "/judge",
        data={
            "question_id": qid,
            "kind": "hit",
            "source_id": source,
            "citation": "DAM@2024-01-01#第九十九条",
            "label": "yes",
        },
    )
    assert r.status_code == 404


def test_another_testers_question_is_out_of_reach(signed_in):
    a, b = signed_in(name="甲"), signed_in(name="乙")
    qid, _ = search(a, "档案")
    assert b.get(f"/q/{qid}").status_code == 404
    assert b.post(f"/q/{qid}/feedback", data={"where": "第四条"}).status_code == 404


def test_miss_resolves_through_citata(signed_in):
    c = signed_in()
    qid, _ = search(c, "完全无关的词")
    r = c.post(f"/q/{qid}/feedback", data={"where": "《示例档案管理办法》第四条"}, follow_redirects=False)
    assert r.headers["location"] == f"/q/{qid}#feedback"  # a note alone does not finish the question
    r = c.post(f"/q/{qid}/feedback", data={"outcome": "none", "where": "公司法第三条"}, follow_redirects=False)
    assert r.headers["location"] == "/?mode=search&done=1"
    page = c.get(f"/q/{qid}").text
    assert f"→ {DAM4}" in page and "已按原样记录" in page
    assert page.count('id="feedback"') == 1 and "找到了吗？" in page and "已记录：没找到" in page
    c.post(f"/q/{qid}/feedback", data={"where": "第五条"})
    assert "已记录：没找到" in c.get(f"/q/{qid}").text  # nor clear the outcome
    mid = re.search(r'action="/miss/(\d+)/remove"', page).group(1)
    c.post(f"/miss/{mid}/remove", data={"question_id": qid})
    assert f"→ {DAM4}" not in c.get(f"/q/{qid}").text


def test_finish_and_export(settings, signed_in, trial_conn, grab):
    from citata_trial import export

    c = signed_in()
    qid, page = search(c, "档案 移交", "档案多久要移交？")
    source = grab(r'data-kind="hit" data-source="(\d+)"', page)
    c.post("/judge", data={"question_id": qid, "kind": "hit", "source_id": source, "citation": DAM4, "label": "yes"})
    c.post(f"/q/{qid}/search", data={"text": "移交 期限"})
    r = c.post(f"/q/{qid}/feedback", data={"outcome": "found", "comment": "我们叫归档"}, follow_redirects=False)
    assert r.status_code == 303
    files = export.export(trial_conn)
    pid = f"p{qid:04d}"
    assert f"{pid}\t档案多久要移交？\t档案 移交|移交 期限\t2025-01-01\n" in files["questions.tsv"]
    assert files["gold.tsv"] == f"{pid}\tDAM#第四条\n"
    assert f"{pid}\t档案 移交\t{DAM4}\t2\t{c.tester['code']}\t" in files["judgments.tsv"]
    assert f"{pid}\tfound\t我们叫归档\t{c.tester['code']}\t" in files["outcomes.tsv"]
    assert c.tester["name"] not in "".join(files.values())


def test_a_comment_alone_is_exported_and_listed_for_admins(signed_in, trial_conn):
    from citata_trial import export

    c, admin = signed_in(name="甲"), signed_in(name="管理员", admin=True)
    assert "还没有反馈" in admin.get("/admin").text
    qid, _ = search(c, "档案 移交", "谁负责移交？")
    quiet, _ = search(c, "档案 销毁", "没有反馈的问题")
    c.post(f"/q/{quiet}/feedback", data={})  # finished, with nothing said
    c.post(f"/q/{qid}/feedback", data={"comment": "第一行\n<b>第二行</b>", "where": "示例办法第九十九条"})
    rows = [r.split("\t") for r in export.export(trial_conn)["outcomes.tsv"].splitlines()]
    assert [r[:4] for r in rows[1:]] == [[f"p{qid:04d}", "", "第一行 <b>第二行</b>", c.tester["code"]]]
    page = admin.get("/admin").text
    assert "谁负责移交？" in page and "没有反馈的问题" not in page
    assert "&lt;b&gt;第二行&lt;/b&gt;" in page and "<b>第二行" not in page  # shown as typed, never as markup
    assert "答案所在条文：示例办法第九十九条" in page
    assert page.count("甲") == 1  # by name in the testers' table only
    assert c.get("/admin").status_code == 403


def test_the_latest_feedback_comes_first_however_old_the_question(signed_in, trial_conn):
    from citata_trial import store

    c = signed_in()
    old, new = search(c, "档案 移交", "先问的")[0], search(c, "档案 移交", "后问的")[0]
    for qid in (old, new):
        c.post(f"/q/{qid}/feedback", data={"outcome": "none"})
    assert [f["question_id"] for f in store.feedback(trial_conn)] == [new, old]
    c.post(f"/q/{old}/feedback", data={"where": "《示例档案管理办法》第五条"})
    assert [f["question_id"] for f in store.feedback(trial_conn)] == [old, new]
    assert [f["question_id"] for f in store.feedback(trial_conn, limit=1)] == [old]


def test_a_wrong_judgement_keeps_a_citation_out_of_gold(signed_in, trial_conn, grab):
    from citata_trial import export

    a, b = signed_in(name="甲"), signed_in(name="乙")
    for c, label in ((a, "yes"), (b, "no")):
        qid, page = search(c, "档案 移交")
        source = grab(r'data-kind="hit" data-source="(\d+)"', page)
        c.post(
            "/judge", data={"question_id": qid, "kind": "hit", "source_id": source, "citation": DAM4, "label": label}
        )
        c.post(f"/q/{qid}/feedback", data={"outcome": "found"})
    gold = export.export(trial_conn)["gold.tsv"]
    assert gold.count("DAM#第四条") == 1  # gold is per question: the tester who said 不相关 adds none


def test_contents_lists_the_documents_in_force(signed_in):
    c = signed_in()
    page = c.get("/kb").text
    assert "示例档案管理办法" in page and re.search(r"共 <span[^>]*>1</span> 件", page)
    assert 'href="/kb"' in c.get("/").text
