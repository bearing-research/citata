"""问答 end to end: a scripted model drives citata's real MCP server (a subprocess) and the app checks quotes."""

import datetime as dt
import json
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
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from citata_trial import agent, auth, config, store
from citata_trial.config import ConfigError, Site, load_site

DAM4 = "DAM@2024-01-01#第四条"
AS_OF = dt.date(2024, 6, 1)
QUOTE = "经办人员应当将档案移交档案管理人员"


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
            return ModelResponse(parts=[ToolCallPart("kb_search", {"query": "档案 移交"})])
        if len(done) == 1:
            hit = as_dict(done[0].content)["hits"][0]["citation"]
            return ModelResponse(parts=[ToolCallPart("kb_get", {"ref": hit})])
        cited = ref or as_dict(done[-1].content)["citation"]
        out = {"text": "业务结束后三十日内移交。[1]", "citations": [{"ref": cited, "quote": quote}]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, out)])

    return fn


def scripted(quote: str = QUOTE, ref: str | None = None) -> FunctionModel:
    return FunctionModel(script(quote, ref), model_name="scripted")


def ask(c, text="档案多久要移交？"):
    r = c.post("/ask", data={"text": text}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def wait(c, qid: int, timeout: float = 60) -> str:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        page = c.get(f"/q/{qid}").text
        if "data-poll" not in page:
            return page
        time.sleep(0.3)
    raise AssertionError("the answer did not finish")


def test_answer_with_checked_citation(signed_in, grab):
    c = signed_in(scripted())
    qid = ask(c)
    page = wait(c, qid)
    assert "业务结束后三十日内移交" in page and "原文核对一致" in page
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
    c.post(f"/a/{aid}/rate", data={"question_id": qid, "rating": "right", "correction": "", "where": ""})
    assert "已评价：对" in c.get(f"/q/{qid}").text


def test_misquote_and_unknown_citation_are_flagged(signed_in):
    c = signed_in(scripted(quote="经办人员可以自行保管档案"))
    page = wait(c, ask(c))
    assert "原文中未找到这段引文" in page
    c = signed_in(scripted(ref="DAM@2024-01-01#第九十九条"), name="乙")
    page = wait(c, ask(c))
    assert "引用的条文不存在" in page


def test_model_searches_open_in_search(signed_in):
    c = signed_in(scripted())
    qid = ask(c)
    wait(c, qid)
    page = c.post(f"/q/{qid}/search", data={"text": "档案 移交"}).text
    assert 'data-kind="hit"' in page and DAM4 in page


def test_follow_up_continues_the_chat(signed_in):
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


def test_failure_ends_the_answer_only(signed_in):
    def boom(messages, info):
        raise ValueError("model is down")

    c = signed_in(FunctionModel(boom, model_name="scripted"))
    page = wait(c, ask(c))
    assert "这次没有答出来" in page


def test_daily_limit(settings, signed_in):
    c = signed_in(scripted())
    for _ in range(settings.daily_limit):
        wait(c, ask(c))
    r = c.post("/ask", data={"text": "再问一个"}, follow_redirects=False)
    assert r.status_code == 429
    assert c.post("/search", data={"text": "档案"}).status_code == 200


def test_export_includes_answers(signed_in, trial_conn, grab):
    from citata_trial import export

    c = signed_in(scripted())
    qid = ask(c)
    page = wait(c, qid)
    aid = int(grab(r'id="a(\d+)"', page))
    c.post(
        f"/a/{aid}/rate",
        data={
            "question_id": qid,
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


@pytest.mark.parametrize("path", ["/a/999999/status"])
def test_status_of_unknown_answer(signed_in, path):
    assert signed_in().get(path).status_code == 404


def test_a_tiny_quote_proves_nothing(signed_in):
    c = signed_in(scripted(quote=" 档案 "))
    assert "原文中未找到这段引文" in wait(c, ask(c))


def test_failed_answers_do_not_use_the_daily_limit(settings, signed_in):
    def boom(messages, info):
        raise ValueError("model is down")

    c = signed_in(FunctionModel(boom, model_name="scripted"))
    for _ in range(settings.daily_limit + 1):
        wait(c, ask(c))
    assert c.post("/ask", data={"text": "还能问"}, follow_redirects=False).status_code == 303


def test_ask_judgements_export_without_a_rating(signed_in, trial_conn, grab):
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
    assert f"{pid}\tDAM#第四条\n" in files["gold.tsv"]  # 引用不对 is about the quote, not the article


def test_a_refused_read_shows_in_the_steps(signed_in):
    base = script()

    def fn(messages, info):
        if not returns(messages):
            return ModelResponse(parts=[ToolCallPart("kb_get", {"ref": "DAM@2024-01-01#第九十九条"})])
        return base(
            [
                m
                for m in messages
                if not any(  # forget the refused read, then go on as usual
                    isinstance(p, ToolReturnPart) and p.tool_name == "kb_get" and p.outcome == "retried"
                    for p in getattr(m, "parts", [])
                )
            ],
            info,
        )

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    page = wait(c, ask(c))
    assert "读取：DAM@2024-01-01#第九十九条（没有这一条）" in page


def test_the_deployments_prompt_and_wording_are_used(settings, signed_in, tmp_path):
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
def test_a_follow_on_search_shows_in_the_steps(signed_in, missing):
    base = script()
    gone = "DAM@2024-01-01#第九十九条"

    def fn(messages, info):
        done = returns(messages)
        if len(done) == 2:  # searched and read: follow on from what was read, then answer as usual
            seed = gone if missing else as_dict(done[-1].content)["citation"]
            return ModelResponse(parts=[ToolCallPart("kb_expand", {"seeds": [seed], "question": "档案多久要移交？"})])
        if len(done) == 3:
            return base(messages[:-2], info)
        return base(messages, info)

    c = signed_in(FunctionModel(fn, model_name="scripted"))
    page = wait(c, ask(c))
    if missing:
        assert f"顺着找：{gone}（没有找成）" in page
    else:
        assert f"顺着找：{DAM4}（" in page and f"顺着找：{DAM4}（0 条）" not in page  # 移交 leads on to 第五条
    assert "原文核对一致" in page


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
    assert agent.build_model(s).profile.get("supports_forced_tool_choice") is forced


def snippet_citer(read_on_retry: bool) -> FunctionModel:
    """Search, then cite the first hit from its snippet without reading it; when sent back, read it or not."""

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        done = returns(messages)
        answered = info.output_tools[0].name
        sent_back = any(p.tool_name == answered for p in done)  # an answer came back, refused
        if not done:
            return ModelResponse(parts=[ToolCallPart("kb_search", {"query": "档案 移交"})])
        if sent_back and read_on_retry and done[-1].tool_name != "kb_get":
            return ModelResponse(parts=[ToolCallPart("kb_get", {"ref": DAM4})])
        out = {"text": "业务结束后三十日内移交。[1]", "citations": [{"ref": DAM4, "quote": QUOTE}]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, out)])

    return FunctionModel(fn, model_name="scripted")


def test_a_citation_from_a_snippet_is_sent_back_to_be_read(signed_in, trial_conn):
    c = signed_in(snippet_citer(read_on_retry=True))
    qid = ask(c)
    page = wait(c, qid)
    assert "原文核对一致" in page and "只看了检索摘要" not in page
    row = trial_conn.execute("SELECT citations FROM trial.answer WHERE question_id = %s", (qid,)).fetchone()
    assert [x["read"] for x in row["citations"]] == [True]


def test_a_citation_still_unread_is_marked(signed_in):
    c = signed_in(snippet_citer(read_on_retry=False))
    page = wait(c, ask(c))
    assert "原文核对一致" in page and "模型没有读这一条的全文，只看了检索摘要" in page


def test_the_read_check_runs_after_another_retry(signed_in):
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
    assert "只看了检索摘要" in page and len(calls) == 4  # search, malformed, sent back, answer


def test_a_provision_read_as_context_counts_as_read():
    ret = ToolReturnPart(
        "kb_get",
        {"citation": "A@2024-01-01#第四条", "context": [{"citation": "A@2024-01-01#第五条"}, {"text": "x"}]},
        tool_call_id="1",
    )
    other = ToolReturnPart("kb_search", {"citation": "A@2024-01-01#第六条"}, tool_call_id="2")
    assert agent.read_citations([ModelRequest(parts=[ret, other])]) == {"A@2024-01-01#第四条", "A@2024-01-01#第五条"}
