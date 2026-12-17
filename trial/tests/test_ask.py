"""问答 end to end: a scripted model drives citata's real MCP server (a subprocess) and the app checks quotes."""

import asyncio
import datetime as dt
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from citata_trial import agent, auth, config, i18n, store
from citata_trial.config import ConfigError, Site, load_site

DAM4 = "DAM@2024-01-01#第四条"
AS_OF = dt.date(2024, 6, 1)
QUOTE = "经办人员应当将档案移交档案管理人员"
LONG = "DAM@2024-01-01#第六条之二"  # longer than a search hit carries whole


def returns(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    return [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]


def as_dict(content) -> dict:
    if isinstance(content, str):
        return json.loads(content)
    return content


def script(quote: str = QUOTE, ref: str | None = None) -> Callable[[list[ModelMessage], AgentInfo], ModelResponse]:
    """Search, read the first hit, answer quoting it."""

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        done = returns(messages)
        if not done:
            return ModelResponse(parts=[ToolCallPart("search_provisions", {"query": "档案 移交"})])
        if len(done) == 1:
            hit = as_dict(done[0].content)["hits"][0]["citation"]
            return ModelResponse(parts=[ToolCallPart("read_provision", {"ref": hit})])
        cited = ref or as_dict(done[-1].content)["citation"]
        out = {"text": "业务结束后三十日内移交。[1]", "citations": [{"ref": cited, "quote": quote}]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, out)])

    return fn


def per_prompt(fn: Callable[[list[ModelMessage], AgentInfo], ModelResponse]) -> FunctionModel:
    """A scripted model that starts its script again at each new prompt (a follow-up), seeing only that turn."""

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        start = max(
            i for i, m in enumerate(messages) if any(isinstance(p, UserPromptPart) for p in getattr(m, "parts", []))
        )
        # the prompt can share its request with the earlier turn's last tool return, which is not this turn's
        first = messages[start]
        own = replace(first, parts=[p for p in first.parts if not isinstance(p, ToolReturnPart)])
        return fn([own, *messages[start + 1 :]], info)

    return FunctionModel(turn, model_name="scripted")


def scripted(quote: str = QUOTE, ref: str | None = None) -> FunctionModel:
    return FunctionModel(script(quote, ref), model_name="scripted")


def ask(c, text="档案多久要移交？"):
    r = c.post("/ask", data={"text": text}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_answer_with_checked_citation(signed_in, grab, wait):
    c = signed_in(scripted())
    qid = ask(c)
    page = wait(c, qid)
    assert "业务结束后三十日内移交" in page and "引文与原文一致" in page
    assert "搜索：档案 移交（" in page and "（0 条）" not in page and f"读取：{DAM4}" in page
    aid = int(grab(r'id="a(\d+)"', page))
    r = c.post(
        "/judge", data={"question_id": qid, "kind": "cite", "source_id": aid, "citation": DAM4, "label": "right"}
    )
    assert r.json() == {"grade": 2}
    r = c.post(
        "/judge", data={"question_id": qid, "kind": "cite", "source_id": aid, "citation": DAM4, "label": "partial"}
    )
    assert r.status_code == 404  # a citation is right or wrong
    c.post(f"/q/{qid}/feedback", data={"answer_id": aid, "rating": "right", "correction": "", "where": ""})
    assert "已评价：正确" in c.get(f"/q/{qid}").text


def test_reply_limit_sent_and_reported_model_shown(signed_in, settings, wait):
    """Every model call carries the reply limit; the answer shows the name the provider reported, not the one asked."""
    limits = []
    fn = script()

    def watched(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        limits.append((info.model_settings or {}).get("max_tokens"))
        return fn(messages, info)

    c = signed_in(FunctionModel(watched, model_name="provider-v1-1017"), settings=replace(settings, max_tokens=1234))
    page = wait(c, ask(c))
    assert "引文与原文一致" in page
    assert limits and set(limits) == {1234}
    assert "模型：provider-v1-1017" in page and "模型：scripted" not in page


def test_a_long_search_ends_in_an_answer(signed_in, settings, wait):
    """A model that would search for ever is made to answer from what it has read when its calls run low."""
    seen = []  # per call: the tools offered, and whether it was told to answer now

    def endless(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(({t.name for t in info.function_tools}, "请根据已经读到的条文作答" in (info.instructions or "")))
        done = returns(messages)
        if info.function_tools:
            if len(done) == 1:
                hit = as_dict(done[0].content)["hits"][0]["citation"]
                return ModelResponse(parts=[ToolCallPart("read_provision", {"ref": hit})])
            return ModelResponse(parts=[ToolCallPart("search_provisions", {"query": f"档案 移交 {len(done)}"})])
        out = {"text": "业务结束后三十日内移交。[1]", "citations": [{"ref": DAM4, "quote": QUOTE}]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, out)])

    c = signed_in(FunctionModel(endless, model_name="scripted"), settings=replace(settings, max_model_calls=6))
    page = wait(c, ask(c))
    assert "引文与原文一致" in page and "这次没能给出回答" not in page
    assert len(seen) == 4  # three with the tools, then the answer
    assert all(tools and not told for tools, told in seen[:3])
    assert seen[3] == (set(), True)


def test_one_feedback_panel_and_own_search_folded(signed_in, grab, wait):
    c = signed_in(per_prompt(script()))
    qid = ask(c)
    page = wait(c, qid)
    assert page.count('id="feedback"') == 1 and page.count("这个回答正确吗？") == 1
    assert "我知道答案在哪一条" in page and "没找到？" not in page
    assert '<details class="card" id="own" >' in page  # 自己搜一搜, folded while unused
    c.post(f"/q/{qid}/followup", data={"text": "那电子档案呢？"})
    page = wait(c, qid)
    last = int(re.findall(r'id="a(\d+)"', page)[-1])
    assert page.count('id="feedback"') == 1
    assert f'name="answer_id" value="{last}"' in page  # the panel rates the latest answer
    c.post(f"/q/{qid}/feedback", data={"answer_id": last, "rating": "wrong", "where": "《示例档案管理办法》第五条"})
    page = c.get(f"/q/{qid}").text
    assert "已评价：错误" in page and "DAM@2024-01-01#第五条" in page
    page = c.post(f"/q/{qid}/search", data={"text": "档案"}).text
    assert '<details class="card" id="own" open>' in page
    assert page.index('id="feedback"') < page.index('id="own"')  # own search below the panel
    # an earlier answer can be rated through the same panel
    first = int(re.findall(r'id="a(\d+)"', page)[0])
    assert f'href="?rate={first}#feedback"' in page and "评价这个回答" in page
    page = c.get(f"/q/{qid}?rate={first}").text
    assert f'name="answer_id" value="{first}"' in page and "评价对象：档案多久要移交？" in page
    r = c.post(f"/q/{qid}/feedback", data={"answer_id": first, "rating": "partial"}, follow_redirects=False)
    assert r.headers["location"] == f"/q/{qid}?rate={first}#feedback"
    page = c.get(f"/q/{qid}").text
    assert f'name="answer_id" value="{last}"' in page and "已评价：部分正确" in page and "已评价：错误" in page


def test_feedback_refuses_another_questions_answer(signed_in, grab, wait):
    c = signed_in(scripted())
    q1 = ask(c)
    a1 = int(grab(r'id="a(\d+)"', wait(c, q1)))
    q2 = ask(c, "另一个问题")
    wait(c, q2)
    assert c.post(f"/q/{q2}/feedback", data={"answer_id": a1, "rating": "right"}).status_code == 404


def test_time_tokens_and_cost(signed_in, trial_conn, grab, wait):
    from citata_trial import web

    c = signed_in(scripted())
    qid = ask(c)
    page = wait(c, qid)
    aid = int(grab(r'id="a(\d+)"', page))
    u = trial_conn.execute("SELECT usage FROM trial.answer WHERE answer_id = %s", (aid,)).fetchone()["usage"]
    assert u["requests"] == 3 and u["input_tokens"] > 0 and u["output_tokens"] > 0
    assert "cost" not in u  # FunctionModel has no price, and none is set
    assert grab(r"用时 (\d+) 秒 · 调用模型 3 次 · 输入 [\d,]+ / 输出 [\d,]+ tokens</p>", page)
    st = c.get(f"/a/{aid}/status").json()
    assert st["usage"] == u and st["elapsed"] >= 0
    a = {"elapsed": 12.4, "usage": {"requests": 2, "input_tokens": 12345, "output_tokens": 678, "cost": "0.03147"}}
    assert web.meter(a, lambda k, **kw: i18n.text("zh", k, **kw)) == (
        "用时 12 秒 · 调用模型 2 次 · 输入 12,345 / 输出 678 tokens · 约 $0.0315"
    )


def test_usage_cost_from_price_or_pydantic_ai():
    from decimal import Decimal

    from pydantic_ai.usage import RunUsage

    u = RunUsage(requests=2, input_tokens=1_000_000, output_tokens=200_000)
    assert agent.usage_dict(u, (Decimal(2), Decimal(10))) == {
        "requests": 2,
        "input_tokens": 1_000_000,
        "output_tokens": 200_000,
        "cost": "4",
    }
    assert "cost" not in agent.usage_dict(u, None)
    u.cost = Decimal("0.5")
    assert agent.usage_dict(u, None)["cost"] == "0.5"
    tiny = RunUsage(requests=1, input_tokens=1, output_tokens=0)
    assert agent.usage_dict(tiny, (Decimal("0.6"), Decimal("3.6")))["cost"] == "0.0000006"


@pytest.mark.parametrize(
    ("value", "ok"),
    [("2,10", True), (" 0.6 , 3.6 ", True), ("2", False), ("a,b", False), ("-1,2", False), ("nan,1", False)],
)
def test_model_price_setting(monkeypatch, value, ok):
    monkeypatch.setenv("TRIAL_MODEL_PRICE", value)
    if ok:
        assert config.from_env().model_price is not None
    else:
        with pytest.raises(ConfigError):
            config.from_env()


def test_misquote_and_unknown_citation_are_flagged(signed_in, wait):
    c = signed_in(scripted(quote="经办人员可以自行保管档案"))
    page = wait(c, ask(c))
    assert "原文中未找到这段引文" in page
    c = signed_in(scripted(ref="DAM@2024-01-01#第九十九条"), name="乙")
    page = wait(c, ask(c))
    assert "引用的条文不存在" in page


def test_model_searches_open_in_search(signed_in, wait):
    c = signed_in(scripted())
    qid = ask(c)
    wait(c, qid)
    page = c.post(f"/q/{qid}/search", data={"text": "档案 移交"}).text
    assert 'data-kind="hit"' in page and DAM4 in page


def test_follow_up_continues_the_chat(signed_in, wait):
    seen: list[int] = []
    base = script()

    def fn(messages, info):
        seen.append(len(messages))
        return base(messages, info)

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    qid = ask(c)
    wait(c, qid)
    first = len(seen)
    c.post(f"/q/{qid}/followup", data={"text": "那电子档案呢？"})
    page = wait(c, qid)
    assert "那电子档案呢" in page
    assert seen[first] > seen[0]  # the follow-up's first request carried the earlier messages


def test_failure_ends_the_answer_only(signed_in, wait):
    def boom(messages, info):
        raise ValueError("model is down")

    c = signed_in(FunctionModel(boom, model_name="scripted"))
    qid = ask(c)
    page = wait(c, qid)
    assert "这次没能给出回答" in page and "用时" not in page  # a failed answer's time may span a restart
    # with no answer to rate, the panel still takes a note of where the answer is
    assert 'id="feedback"' in page and 'name="answer_id"' not in page and 'name="rating"' not in page
    c.post(f"/q/{qid}/feedback", data={"where": "《示例档案管理办法》第四条"})
    assert f"→ {DAM4}" in c.get(f"/q/{qid}").text


def test_a_note_alone_keeps_the_rating(signed_in, grab, wait):
    c = signed_in(scripted())
    qid = ask(c)
    aid = int(grab(r'id="a(\d+)"', wait(c, qid)))
    c.post(f"/q/{qid}/feedback", data={"answer_id": aid, "rating": "right", "correction": "对"})
    c.post(f"/q/{qid}/feedback", data={"where": "第五条"})
    page = c.get(f"/q/{qid}").text
    assert "已评价：正确" in page and ">对</textarea>" in page
    # the note has a form of its own, so noting never resubmits the rating
    assert '<input id="where" name="where" type="text" required' in page and page.count('name="where"') == 1


def test_daily_limit(settings, signed_in, wait):
    c = signed_in(scripted())
    for _ in range(settings.daily_limit):
        wait(c, ask(c))
    r = c.post("/ask", data={"text": "再问一个"}, follow_redirects=False)
    assert r.status_code == 429
    assert c.post("/search", data={"text": "档案"}).status_code == 200


def test_export_includes_answers(signed_in, trial_conn, grab, wait):
    from citata_trial import export

    c = signed_in(scripted())
    qid = ask(c)
    page = wait(c, qid)
    aid = int(grab(r'id="a(\d+)"', page))
    c.post(
        f"/q/{qid}/feedback",
        data={
            "answer_id": aid,
            "rating": "partial",
            "correction": "还要看第五条",
            "where": "《示例档案管理办法》第五条",
        },
    )
    files = export.export(trial_conn)
    pid = f"p{qid:04d}"
    assert f"{pid}\tscripted\t档案 移交\t{DAM4}\t1\t1\tpartial\t还要看第五条\t" in files["answers.tsv"]
    assert f"{pid}\t《示例档案管理办法》第五条\tDAM@2024-01-01#第五条" in files["misses.tsv"]
    assert "DAM#第五条" in files["gold.tsv"]


def test_a_correction_without_a_rating_is_exported_and_listed(signed_in, trial_conn, grab, wait):
    from citata_trial import export, store

    c, admin = signed_in(scripted()), signed_in(name="管理员", admin=True)
    qid = ask(c)
    aid = int(grab(r'id="a(\d+)"', wait(c, qid)))
    c.post(f"/q/{qid}/feedback", data={"answer_id": aid, "correction": "还要看第五条"})
    assert (
        f"p{qid:04d}\tscripted\t档案 移交\t{DAM4}\t1\t1\t\t还要看第五条\t" in export.export(trial_conn)["answers.tsv"]
    )
    page = admin.get("/admin").text
    assert "正确答案：还要看第五条" in page and "回答评价" not in page
    c.post(f"/q/{qid}/feedback", data={"answer_id": aid, "rating": "wrong", "correction": "还要看第五条"})
    assert "回答评价：错误" in admin.get("/admin").text
    later = ask(c)
    wait(c, later)
    c.post(f"/q/{later}/feedback", data={"where": "《示例档案管理办法》第五条"})
    assert [f["question_id"] for f in store.feedback(trial_conn)] == [later, qid]
    c.post(f"/q/{qid}/feedback", data={"answer_id": aid, "rating": "partial"})  # an old question, rated again
    assert [f["question_id"] for f in store.feedback(trial_conn)] == [qid, later]


def test_the_models_cut_searches_are_recorded(signed_in, trial_conn, wait):
    from citata_trial import export

    base = script()

    def fn(messages, info):
        done = returns(messages)
        if len(done) == 0:
            return ModelResponse(parts=[ToolCallPart("search_provisions", {"query": "档案", "limit": 1})])
        if len(done) == 1:
            return ModelResponse(parts=[ToolCallPart("search_provisions", {"query": "档案 移交"})])
        # then as usual, from the second search on
        return base([m for m in messages if not any(p is done[0] for p in getattr(m, "parts", []))], info)

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    qid = ask(c)
    page = wait(c, qid)
    c.post(f"/q/{qid}/feedback", data={"answer_id": re.findall(r'id="a(\d+)"', page)[0], "rating": "right"})
    rows = [r.split("\t") for r in export.export(trial_conn)["answers.tsv"].splitlines()]
    row = dict(zip(rows[0], rows[1], strict=True))
    assert (row["searches"], row["searches_truncated"]) == ("档案|档案 移交", "1 0")


@pytest.mark.parametrize("path", ["/a/999999/status"])
def test_status_of_unknown_answer(signed_in, path):
    assert signed_in().get(path).status_code == 404


def test_a_tiny_quote_proves_nothing(signed_in, wait):
    c = signed_in(scripted(quote=" 档案 "))
    assert "原文中未找到这段引文" in wait(c, ask(c))


def test_failed_answers_do_not_use_the_daily_limit(settings, signed_in, wait):
    def boom(messages, info):
        raise ValueError("model is down")

    c = signed_in(FunctionModel(boom, model_name="scripted"))
    for _ in range(settings.daily_limit + 1):
        wait(c, ask(c))
    assert c.post("/ask", data={"text": "还能问"}, follow_redirects=False).status_code == 303


def test_ask_judgements_export_without_a_rating(signed_in, trial_conn, grab, wait):
    from citata_trial import export

    c = signed_in(scripted())
    qid = ask(c)
    page = wait(c, qid)
    aid = int(grab(r'id="a(\d+)"', page))
    c.post("/judge", data={"question_id": qid, "kind": "cite", "source_id": aid, "citation": DAM4, "label": "wrong"})
    page = c.post(f"/q/{qid}/search", data={"text": "档案 移交"}).text
    source = grab(r'data-kind="hit" data-source="(\d+)"', page)
    c.post("/judge", data={"question_id": qid, "kind": "hit", "source_id": source, "citation": DAM4, "label": "yes"})
    files = export.export(trial_conn)
    pid = f"p{qid:04d}"
    assert f"{pid}\tanswer\t{DAM4}\t0\t" in files["judgments.tsv"]
    assert f"{pid}\tDAM#第四条\n" in files["gold.tsv"]  # 引用有误 is about the quote, not the article


def test_a_refused_read_shows_in_the_steps(signed_in, wait):
    base = script()

    def fn(messages, info):
        if not returns(messages):
            return ModelResponse(parts=[ToolCallPart("read_provision", {"ref": "DAM@2024-01-01#第九十九条"})])
        return base(
            [
                m
                for m in messages
                if not any(  # forget the refused read, then go on as usual
                    isinstance(p, ToolReturnPart) and p.tool_name == "read_provision" and p.outcome == "retried"
                    for p in getattr(m, "parts", [])
                )
            ],
            info,
        )

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    page = wait(c, ask(c))
    assert "读取：DAM@2024-01-01#第九十九条（条文不存在）" in page


def test_the_deployments_prompt_and_wording_are_used(settings, signed_in, tmp_path, wait):
    (tmp_path / "site.toml").write_text(
        'instructions = "只按条文回答。测试提示词。"\nstarters = ["档案多久要移交？"]\nfooter = "测试页脚"\n',
        encoding="utf-8",
    )
    site = load_site(tmp_path / "site.toml")
    assert site.get("ask_label", "zh") == Site().get("ask_label", "zh")  # keys left out keep their defaults
    seen: list[str | None] = []
    base = script()

    def fn(messages, info):
        seen.append(info.instructions)
        return base(messages, info)

    c = signed_in(FunctionModel(fn, model_name="scripted"), settings=replace(settings, site=site))
    home = c.get("/?mode=ask").text
    assert "档案多久要移交？" in home and "测试页脚" in home
    wait(c, ask(c))
    assert seen and all(i == "只按条文回答。测试提示词。" for i in seen)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ('prompt = "x"\n', "unknown keys"),
        ("starters = 3\n", "list of strings"),
        ('instructions = "  "\n', "empty"),
        ("instructions = \n", "cannot read"),
    ],
)
def test_a_bad_site_file_is_refused(tmp_path, text, error):
    (tmp_path / "site.toml").write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=error):
        load_site(tmp_path / "site.toml")


def test_the_example_site_file_is_the_default():
    example = Path(__file__).resolve().parents[1] / "deploy" / "site.example.toml"
    assert load_site(example) == Site()


def test_one_answer_at_a_time_per_question(trial_conn):
    t = auth.add_tester(trial_conn, "王五")
    qid = store.new_question(trial_conn, t["tester_id"], "档案多久要移交？", "ask", AS_OF)
    first = store.new_answer_within(trial_conn, t["tester_id"], qid, "档案多久要移交？", "scripted", 5)
    assert first is not None
    with pytest.raises(store.Busy):
        store.new_answer_within(trial_conn, t["tester_id"], qid, "那电子档案呢？", "scripted", 5)
    store.fail_answer(trial_conn, first, "test")
    assert store.new_answer_within(trial_conn, t["tester_id"], qid, "那电子档案呢？", "scripted", 5) is not None


@pytest.mark.parametrize("missing", [False, True])
def test_a_follow_on_search_shows_in_the_steps(signed_in, missing, wait):
    base = script()
    gone = "DAM@2024-01-01#第九十九条"

    def fn(messages, info):
        done = returns(messages)
        if len(done) == 2:  # searched and read: follow on from what was read, then answer as usual
            seed = gone if missing else as_dict(done[-1].content)["citation"]
            return ModelResponse(
                parts=[ToolCallPart("expand_question", {"seeds": [seed], "question": "档案多久要移交？"})]
            )
        if len(done) == 3:
            return base(messages[:-2], info)
        return base(messages, info)

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    page = wait(c, ask(c))
    if missing:
        assert f"关联查找：{gone}（未成功）" in page
    else:
        assert f"关联查找：{DAM4}（" in page and f"关联查找：{DAM4}（0 条）" not in page  # 移交 leads on to 第五条
    assert "引文与原文一致" in page


@pytest.mark.parametrize(("value", "forced"), [(None, True), ("1", True), ("0", False), ("false", False)])
def test_a_forced_tool_choice_can_be_turned_off(monkeypatch, value, forced):
    """Claude Sonnet and Opus 5.5 refuse tool_choice "required", which an output tool asks for by default."""
    monkeypatch.setenv("TRIAL_MODEL", "some-model")
    monkeypatch.setenv("TRIAL_MODEL_BASE_URL", "https://models.example/v1/")
    monkeypatch.setenv("TRIAL_MODEL_API_KEY", "not-a-key")
    if value is None:
        monkeypatch.delenv("TRIAL_MODEL_FORCED_TOOL_CHOICE", raising=False)
    else:
        monkeypatch.setenv("TRIAL_MODEL_FORCED_TOOL_CHOICE", value)
    s = config.from_env()
    assert s.forced_tool_choice is forced
    profile = agent.build_model(s).profile
    assert profile.get("supports_forced_tool_choice") is forced
    assert profile.get("openai_chat_supports_max_completion_tokens") is False  # the reply limit goes as max_tokens


def snippet_citer(read_on_retry: bool) -> FunctionModel:
    """Search, then cite the first hit from its snippet without reading it (第六条之二 of the test text is longer
    than a hit carries whole); when sent back, read it or not."""

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        done = returns(messages)
        answered = info.output_tools[0].name
        sent_back = any(p.tool_name == answered for p in done)  # an answer came back, refused
        if not done:
            return ModelResponse(parts=[ToolCallPart("search_provisions", {"query": "备份 介质"})])
        if sent_back and read_on_retry and done[-1].tool_name != "read_provision":
            return ModelResponse(parts=[ToolCallPart("read_provision", {"ref": LONG})])
        out = {
            "text": "电子档案应当定期备份。[1]",
            "citations": [{"ref": LONG, "quote": "电子档案应当定期备份到离线介质"}],
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, out)])

    return FunctionModel(fn, model_name="scripted")


def test_a_citation_from_a_snippet_is_sent_back_to_be_read(signed_in, trial_conn, wait):
    c = signed_in(snippet_citer(read_on_retry=True))
    qid = ask(c)
    page = wait(c, qid)
    assert "引文与原文一致" in page and "只看了搜索摘要" not in page
    row = trial_conn.execute("SELECT citations FROM trial.answer WHERE question_id = %s", (qid,)).fetchone()
    assert [x["read"] for x in row["citations"]] == [True]


def test_a_citation_still_unread_is_marked(signed_in, wait):
    c = signed_in(snippet_citer(read_on_retry=False))
    page = wait(c, ask(c))
    assert "引文与原文一致" in page and "模型没有读这一条的全文，只看了搜索摘要" in page


def test_the_read_check_runs_after_another_retry(signed_in, wait):
    """An answer refused for another reason first (a malformed citation list) is still checked for unread citations."""
    base = snippet_citer(read_on_retry=False).function
    calls = []

    def fn(messages, info):
        calls.append(1)
        if len(returns(messages)) == 1:  # the first answer is malformed
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"text": "x", "citations": "bad"})])
        return base(messages, info)

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    page = wait(c, ask(c))
    assert "只看了搜索摘要" in page and len(calls) == 4  # search, malformed, sent back, answer


def test_a_provision_read_as_context_counts_as_read():
    ret = ToolReturnPart(
        "read_provision",
        {"citation": "A@2024-01-01#第四条", "context": [{"citation": "A@2024-01-01#第五条"}, {"text": "x"}]},
        tool_call_id="1",
    )
    other = ToolReturnPart("search_provisions", {"citation": "A@2024-01-01#第六条"}, tool_call_id="2")
    assert agent.read_citations([ModelRequest(parts=[ret, other])]) == {"A@2024-01-01#第四条", "A@2024-01-01#第五条"}


def test_answers_beyond_the_cap_wait_their_turn(settings, signed_in, trial_conn, wait):
    gate = {"open": False}
    base = script()

    async def slow(messages, info):
        while not gate["open"]:
            await asyncio.sleep(0.05)
        return base(messages, info)

    c = signed_in(FunctionModel(slow, model_name="scripted"), settings=replace(settings, max_running=1))
    q1, q2 = ask(c), ask(c, "另一个问题")
    aid = int(re.search(r'data-poll="(\d+)"', c.get(f"/q/{q2}").text).group(1))
    end = time.monotonic() + 30
    while not c.get(f"/a/{aid}/status").json()["queued"]:  # the second has reached the queue
        assert time.monotonic() < end, "the second answer never queued"
        time.sleep(0.1)
    first, second = (c.get(f"/q/{q}").text for q in (q1, q2))
    assert "正在查找条文" in first and "前面还有别人的问题在回答" in second
    assert "data-queued" in second and c.get(f"/a/{aid}/status").json()["elapsed"] == 0  # no clock while it waits
    gate["open"] = True
    for q in (q1, q2):
        assert "引文与原文一致" in wait(c, q)
    # the second answer's time counts from its turn, not from when it was asked
    row = trial_conn.execute(
        "SELECT started_at > created_at AS waited FROM trial.answer WHERE answer_id = %s", (aid,)
    ).fetchone()
    assert row["waited"]


def test_pool_and_cap_settings(monkeypatch):
    monkeypatch.setenv("TRIAL_MAX_RUNNING", "2")
    monkeypatch.setenv("TRIAL_DB_POOL", "3")
    monkeypatch.setenv("TRIAL_MODEL_MAX_TOKENS", "4096")
    s = config.from_env()
    assert (s.max_running, s.db_pool, s.max_tokens) == (2, 3, 4096)
    monkeypatch.setenv("TRIAL_MAX_MODEL_CALLS", "3")
    with pytest.raises(ConfigError):
        config.from_env()  # three are kept for answering, so none would be left to look
    monkeypatch.delenv("TRIAL_MAX_MODEL_CALLS")
    monkeypatch.setenv("TRIAL_MODEL_MAX_TOKENS", "0")
    assert config.from_env().max_tokens == 0  # none sent
    monkeypatch.setenv("TRIAL_MODEL_MAX_TOKENS", "-1")
    with pytest.raises(ConfigError):
        config.from_env()
    monkeypatch.delenv("TRIAL_MODEL_MAX_TOKENS")
    monkeypatch.setenv("TRIAL_MAX_RUNNING", "0")
    with pytest.raises(ConfigError):
        config.from_env()
    monkeypatch.setenv("TRIAL_MAX_RUNNING", "2")
    for bad in ("60s", "-1", "inf", "nan"):
        monkeypatch.setenv("TRIAL_SHUTDOWN_GRACE", bad)
        with pytest.raises(ConfigError):
            config.from_env()


@pytest.mark.parametrize(("grace", "finished"), [(30.0, True), (0.3, False)])
def test_stopping_the_app_lets_running_answers_finish(settings, signed_in, trial_conn, grace, finished):
    gate = {"open": False}
    base = script()

    async def slow(messages, info):
        while not gate["open"]:
            await asyncio.sleep(0.05)
        return base(messages, info)

    s = replace(settings, max_running=1, shutdown_grace=grace)
    c = signed_in(FunctionModel(slow, model_name="scripted"), settings=s)
    q1, q2 = ask(c), ask(c, "另一个问题")
    a2 = int(re.search(r'data-poll="(\d+)"', c.get(f"/q/{q2}").text).group(1))
    end = time.monotonic() + 30
    while not c.get(f"/a/{a2}/status").json()["queued"]:
        assert time.monotonic() < end
        time.sleep(0.1)
    timer = threading.Timer(1.0, lambda: gate.update(open=True))
    timer.start()
    try:
        c.__exit__(None, None, None)  # the app stops while q1 runs and q2 waits (the fixture then leaves it closed)
    finally:
        timer.cancel()
        timer.join()
    rows = trial_conn.execute(
        "SELECT q.question_id, a.status, a.error FROM trial.answer a JOIN trial.question q USING (question_id)"
        " WHERE q.question_id IN (%s, %s) ORDER BY a.answer_id",
        (q1, q2),
    ).fetchall()
    assert rows[0]["status"] == ("done" if finished else "failed")
    # the waiting one never starts: it is refused as soon as the app starts stopping, not when a slot frees
    assert rows[1]["status"] == "failed" and rows[1]["error"] == "app restarted"


def test_a_hit_with_its_whole_text_counts_as_read():
    hits = {
        "hits": [
            {"citation": "A@2024-01-01#第四条", "snippet": "…", "text": "第四条 全文"},
            {"citation": "A@2024-01-01#第五条", "snippet": "…"},  # a snippet alone is not read
        ]
    }
    ret = ToolReturnPart("search_provisions", hits, tool_call_id="1")
    assert agent.read_citations([ModelRequest(parts=[ret])]) == {"A@2024-01-01#第四条"}


def test_a_search_for_another_day_is_a_step_not_a_query_of_the_question(signed_in, trial_conn, wait):
    """The model may ask about another day; that search is not one for the question's day, so it is not kept as one
    of the question's queries (which are exported for measuring search)."""

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        done = returns(messages)
        if not done:
            return ModelResponse(
                parts=[ToolCallPart("search_provisions", {"query": "档案 移交", "as_of": "2021-01-01"})]
            )
        if len(done) == 1:
            return ModelResponse(parts=[ToolCallPart("search_provisions", {"query": "档案 移交"})])
        if len(done) == 2:
            return ModelResponse(parts=[ToolCallPart("read_provision", {"ref": DAM4})])
        out = {"text": "业务结束后三十日内移交。[1]", "citations": [{"ref": DAM4, "quote": QUOTE}]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, out)])

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    qid = ask(c)
    assert "引文与原文一致" in wait(c, qid)
    steps = trial_conn.execute("SELECT steps FROM trial.answer WHERE question_id = %s", (qid,)).fetchone()["steps"]
    assert steps[0]["tool"] == "search_provisions" and steps[0]["as_of"] == "2021-01-01"
    queries = trial_conn.execute("SELECT text FROM trial.query WHERE question_id = %s", (qid,)).fetchall()
    assert [r["text"] for r in queries] == ["档案 移交"]  # the script's own search, for the question's day


def test_an_expansion_reference_with_its_whole_text_counts_as_read():
    out = {
        "references": [{"citation": "A@2024-01-01#第四条", "text": "第四条 全文"}, {"citation": "A@2024-01-01#第九条"}],
        "hits": [{"citation": "A@2024-01-01#第五条", "text": "第五条 全文"}],
    }
    ret = ToolReturnPart("expand_question", out, tool_call_id="1")
    assert agent.read_citations([ModelRequest(parts=[ret])]) == {"A@2024-01-01#第四条", "A@2024-01-01#第五条"}
