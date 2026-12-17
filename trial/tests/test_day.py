"""The day a question is about: today unless the tester chooses another."""

import datetime as dt
import re
from dataclasses import replace

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from citata_trial import export
from citata_trial.kb import KB

NOT_TODAY = "提问时选择了其他日期"


def question_id(page: str) -> int:
    m = re.search(r"/q/(\d+)/search", page)
    assert m, page
    return int(m.group(1))


def test_search_finds_the_version_in_force_that_day(signed_in):
    c = signed_in()
    page = c.post("/search", data={"text": "档案 移交", "on": "2022-06-30"}).text
    assert "DAM@2020-01-01#第四条" in page and "DAM@2024-01-01" not in page and "十五日" in page
    assert "依据 2022-06-30 有效的条文" in page and NOT_TODAY in page and "已有新版本，2024-01-01起施行" in page
    page = c.post(f"/q/{question_id(page)}/search", data={"text": "档案"}).text  # searching again keeps the day
    assert "DAM@2024-01-01" not in page


@pytest.mark.parametrize("on", [None, "", " ", "2025-01-01"])
def test_the_day_is_today_unless_chosen(signed_in, on):
    c = signed_in()
    page = c.post("/search", data={"text": "档案 移交"} | ({} if on is None else {"on": on})).text
    assert "DAM@2024-01-01#第四条" in page and "DAM@2020-01-01" not in page
    assert "依据 2025-01-01 有效的条文" in page and NOT_TODAY not in page


def test_a_day_before_any_version_finds_nothing_and_says_why(signed_in):
    page = signed_in().post("/search", data={"text": "档案 移交", "on": "2019-12-31"}).text
    assert "没有找到结果" in page and "可能是当时的版本尚未收录" in page


@pytest.mark.parametrize("on", ["2024-02-30", "0022-06-30", "2205-06-30", "x"])
@pytest.mark.parametrize("url", ["/ask", "/search"])
def test_a_bad_date_is_refused(signed_in, trial_conn, url, on):
    r = signed_in().post(url, data={"text": "档案 移交", "on": on})
    assert r.status_code == 422 and "日期无效" in r.json()["detail"]
    assert trial_conn.execute("SELECT count(*) AS n FROM trial.question").fetchone()["n"] == 0


@pytest.mark.parametrize("url", ["/", "/kb"])
def test_a_bad_date_in_an_address_gives_today(signed_in, url):
    r = signed_in().get(url, params={"on": "0022-06-30"})
    assert r.status_code == 200 and "日期无效" in r.text and 'type="date" value="2025-01-01"' in r.text


def answering(seen: list) -> FunctionModel:
    """A model that reads 第四条 without a date, then quotes what it read."""

    def fn(messages, info):
        seen.append(info.instructions)
        read = [p for m in messages[-1:] for p in m.parts if getattr(p, "tool_name", "") == "read_provision"]
        if not read:
            return ModelResponse(parts=[ToolCallPart("read_provision", {"ref": "DAM#第四条"})])
        days = "十五日" if "十五日" in str(read[0].content) else "三十日"
        cited = re.search(r"DAM@[\d-]+#第四条", str(read[0].content))
        assert cited
        reply = {
            "text": f"{days}内移交 [1]",
            "citations": [{"ref": cited.group(0), "quote": f"业务活动结束后{days}内，经办人员应当将档案移交"}],
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, reply)])

    return FunctionModel(fn, model_name="scripted")


def test_an_answer_and_its_follow_up_rest_on_that_day(signed_in, trial_conn, grab, wait):
    seen: list[str | None] = []
    c = signed_in(answering(seen))
    r = c.post("/ask", data={"text": "档案多久要移交？", "on": "2022-06-30"})
    qid = int(grab(r"/q/(\d+)", str(r.url)))
    page = wait(c, qid)
    assert "十五日内移交" in page and "引文与原文一致" in page and "DAM@2020-01-01#第四条" in page
    c.post(f"/q/{qid}/followup", data={"text": "从哪一天起算？"})
    assert "DAM@2024-01-01" not in wait(c, qid)
    assert len(seen) == 4 and all("2022-06-30" in (i or "") for i in seen)
    aid = int(grab(r'id="a(\d+)"', page))
    c.post(f"/q/{qid}/feedback", data={"answer_id": aid, "rating": "right"})
    rows = [x.split("\t") for x in export.export(trial_conn)["questions.tsv"].splitlines()]
    assert rows[0][-1] == "as_of" and rows[1][-1] == "2022-06-30"


def test_todays_prompt_does_not_mention_a_day(signed_in, grab, wait):
    seen: list[str | None] = []
    c = signed_in(answering(seen))
    r = c.post("/ask", data={"text": "档案多久要移交？", "on": "2025-01-01"})
    assert "三十日内移交" in wait(c, int(grab(r"/q/(\d+)", str(r.url))))
    assert seen and not any("2025-01-01" in (i or "") for i in seen)


def test_the_list_of_documents_and_the_form_take_a_day(signed_in):
    c = signed_in()
    assert "2020-01-01 起施行" in c.get("/kb?on=2022-06-30").text
    assert "没有收录 2019-12-31 有效的文件" in c.get("/kb?on=2019-12-31").text
    assert 'type="date" value="2022-06-30"' in c.get("/?mode=search&on=2022-06-30").text
    assert 'type="date" value="2025-01-01"' in c.get("/").text


def test_a_page_left_open_overnight_still_means_today(signed_in):
    page = signed_in().post("/search", data={"text": "档案", "on": "2024-12-31", "shown": "2024-12-31"}).text
    assert "依据 2025-01-01 有效的条文" in page


def test_a_question_asked_for_today_stays_one_tomorrow(settings, signed_in):
    c = signed_in()
    qids = [question_id(c.post("/search", data={"text": "档案", "on": on}).text) for on in ("", "2022-06-30")]
    later = signed_in(settings=replace(settings, as_of=dt.date(2025, 1, 2)))
    later.cookies = c.cookies
    assert [NOT_TODAY in later.get(f"/q/{q}").text for q in qids] == [False, True]


def test_a_day_to_come_is_worded_as_one(signed_in):
    page = signed_in().post("/search", data={"text": "档案 移交", "on": "2026-01-01"}).text
    assert "所选日期尚未到来" in page and NOT_TODAY not in page


def test_the_next_question_keeps_the_day(signed_in):
    c = signed_in()
    page = c.post("/search", data={"text": "档案", "on": "2022-06-30"}).text
    assert '"/?mode=search&amp;on=2022-06-30"' in page
    r = c.post(f"/q/{question_id(page)}/feedback", data={"outcome": "found"})
    assert 'name="on" type="date" value="2022-06-30"' in r.text


def test_a_citation_of_another_days_version_is_marked(signed_in, trial_conn, grab, wait):
    def fn(messages, info):
        if not any(getattr(p, "tool_name", "") == "read_provision" for m in messages for p in m.parts):
            return ModelResponse(parts=[ToolCallPart("read_provision", {"ref": "DAM@2024-01-01#第四条"})])
        cite = {"ref": "DAM@2024-01-01#第四条", "quote": "业务活动结束后三十日内，经办人员应当将档案移交"}
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"text": "三十日 [1]", "citations": [cite]})]
        )

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    for on, marked in (("2022-06-30", True), ("2025-01-01", False)):
        r = c.post("/ask", data={"text": "档案多久要移交？", "on": on})
        qid = int(grab(r"/q/(\d+)", str(r.url)))
        page = wait(c, qid)
        assert ("这一版本在 2022-06-30 并不有效" in page) is marked
        judged = {"question_id": qid, "kind": "cite", "source_id": grab(r'id="a(\d+)"', page)}
        r = c.post("/judge", data=judged | {"citation": "DAM@2024-01-01#第四条", "label": "right"})
        assert r.json() == {"grade": 2}
        c.post(f"/q/{qid}/feedback", data={"where": "DAM@2024-01-01#第四条"})
    files = export.export(trial_conn)
    # only the question asked for today (the last) names gold: that version did not apply on the other's day
    assert files["gold.tsv"].splitlines() == [f"p{qid:04d}\tDAM#第四条"]
    assert [x.split("\t")[-1] for x in files["answers.tsv"].splitlines()] == ["in_force", "0", "1"]


def test_a_corpus_without_effective_dates_is_named(signed_in, grab, wait, monkeypatch):
    monkeypatch.setattr(KB, "undated", lambda self, person: ["示例指南"])
    seen: list[str | None] = []
    c = signed_in(answering(seen))
    r = c.post("/ask", data={"text": "档案多久要移交？", "on": "2022-06-30"})
    page = wait(c, int(grab(r"/q/(\d+)", str(r.url))))
    assert "以下资料不区分施行日期，显示的是最新版本：示例指南" in page
    assert seen and all("返回的始终是最新版本" in (i or "") and "示例指南" in (i or "") for i in seen)


def test_the_full_text_says_when_the_newer_version_starts(signed_in):
    page = signed_in().get("/provision", params={"ref": "DAM@2020-01-01#第四条", "on": "2022-06-30"}).text
    assert "十五日" in page and "已有更新版本，2024-01-01起施行" in page
