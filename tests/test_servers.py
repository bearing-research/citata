import asyncio
import datetime as dt
import hashlib
import json

import psycopg
import pytest

from citata import load
from citata.db import connect
from citata.mcp_server import build
from citata.service import Session


@pytest.fixture
def client(kb, monkeypatch, web_app):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.setenv("CITATA_ALLOWED_HOSTS", "testserver")  # the test client's host name
    monkeypatch.delenv("CITATA_DEV_PERSON", raising=False)
    return web_app()


H = {"X-Remote-User": "reader"}


def test_api_refuses_without_a_person(client):
    assert client.get("/api/corpora").status_code == 401
    assert client.get("/").status_code == 401


def test_api(client):
    assert {c["corpus_key"] for c in client.get("/api/corpora", headers=H).json()["corpora"]} == {"law", "std", "paper"}
    r = client.get("/api/search", params={"q": "移交档案管理人员", "as_of": "2026-08-01"}, headers=H).json()
    assert r["hits"][0]["citation"] == "DAM@2026-05-01#第四条"
    r = client.get("/api/provision", params={"ref": "WH1#3.1.2第2款", "as_of": "2025-07-01"}, headers=H).json()
    assert r["pinpoint"]["text"] == "2 货架之间的距离不应小于1.2m；"
    assert client.get("/api/versions", params={"work": "DAM"}, headers=H).json()["versions"]
    assert client.get("/api/related", params={"ref": "WH1#3.1.2", "as_of": "2025-07-01"}, headers=H).json()["relations"]
    r = client.get(
        "/api/check", params={"ref": "DAM@2024-12-01#第四条", "quote": "三十日内", "on": "2025-02-01"}, headers=H
    ).json()
    assert r["quote_found"] and r["in_force_on"]
    assert client.get("/api/provision", params={"ref": "DAM#第九十条"}, headers=H).status_code == 404
    assert client.get("/api/search", headers=H).status_code == 422
    assert client.get("/api/search", params={"q": "x", "limit": 500}, headers=H).status_code == 422
    assert client.get("/api/search", params={"q": "x", "match": "some"}, headers=H).status_code == 422
    r = client.get("/api/search", params={"q": "移交 飞机", "as_of": "2026-08-01"}, headers=H).json()
    assert r["match_mode"] == "any" and r["hits"]
    r = client.get("/api/search", params={"q": "移交 飞机", "match": "all"}, headers=H).json()
    assert r["match_mode"] == "all" and r["hits"] == []


def test_api_expand(client):
    params = {"seed": ["DAM#第四条"], "q": "经办人员多久内要交档案", "as_of": "2025-06-30"}
    r = client.get("/api/expand", params=params, headers=H).json()
    assert r["seeds"] == ["DAM@2024-12-01#第四条"] and r["terms"] and r["references"] == []
    hit = next(h for h in r["hits"] if h["citation"] == "DAM@2024-12-01#第五条")
    assert hit["match"] == "expansion" and hit["via"]["term"] == "移交"
    r = client.get("/api/expand", params={**params, "exclude": ["DAM#第五条"]}, headers=H).json()
    assert "DAM@2024-12-01#第五条" not in [h["citation"] for h in r["hits"]]
    assert client.get("/api/expand", params={"q": "x"}, headers=H).status_code == 422
    assert client.get("/api/expand", params={**params, "seed": ["DAM#第一条"] * 11}, headers=H).status_code == 422
    assert client.get("/api/expand", params={**params, "seed": ["SECRET#第四条"]}, headers=H).status_code == 404


def test_optional_parts_are_left_out(client):
    r = client.get("/api/provision", params={"ref": "DAM#第一条", "as_of": "2027-01-01"}, headers=H).json()
    assert "pinpoint" not in r and "context" not in r and r["version"]["effective_to"] is None
    r = client.get("/api/check", params={"ref": "DAM#第一条"}, headers=H).json()
    assert set(r) == {"resolves", "citation", "cite_as", "text_hash"} and r["citation"] == "DAM@2026-05-01#第一条"


def test_openapi(client):
    spec = client.get("/openapi.json").json()
    assert {
        "/api/search",
        "/api/expand",
        "/api/provision",
        "/api/versions",
        "/api/related",
        "/api/check",
        "/api/corpora",
    } <= set(spec["paths"])
    assert "/p" not in spec["paths"]
    assert client.get("/docs").status_code == 404  # would load scripts from a CDN


def test_groups_header(client):
    h = {**H, "X-Remote-Groups": "staff, legal"}
    assert "restricted" in {c["corpus_key"] for c in client.get("/api/corpora", headers=h).json()["corpora"]}


def test_pages(client):
    page = client.get("/", params={"q": "电子档案", "as_of": "2025-06-30"}, headers=H).text
    assert "No provision has every word" not in page
    assert "No provision has every word" in client.get("/", params={"q": "电子档案 飞机"}, headers=H).text
    assert "DAM@2024-12-01#第六条" in page and "<script" not in page
    page = client.get("/p", params={"ref": "DAM@2024-12-01#第四条", "as_of": "2025-06-30"}, headers=H).text
    assert "三十日内" in page and "2026-05-01" in page


def test_page_says_which_version_a_carried_link_was_made_on(client):
    # 第六条 reads the same in both versions; the relation was made on the first.
    made_on = "made on DAM@2024-12-01#第六条"
    assert made_on in client.get("/p", params={"ref": "DAM#第六条", "as_of": "2026-08-01"}, headers=H).text
    assert made_on not in client.get("/p", params={"ref": "DAM#第六条", "as_of": "2025-06-30"}, headers=H).text
    r = client.get("/api/related", params={"ref": "DAM#第六条", "as_of": "2025-06-30"}, headers=H).json()
    assert r["relations"] and "made_on" not in r["relations"][0]


def test_page_escapes_the_query(client):
    page = client.get("/", params={"q": "<script>alert(1)</script>"}, headers=H).text
    assert "<script>alert" not in page


def test_mcp_tools(kb):
    with connect(kb) as conn:
        _mcp_tools(build(Session(person="agent-user", as_of=dt.date(2025, 6, 30), session_id="sess"), conn, True))


def _mcp_tools(server):
    async def go():
        tools = {t.name: t for t in await server.list_tools()}
        assert set(tools) == {
            *{"search_provisions", "read_provision", "list_versions", "list_related", "check_quotes", "list_contents"},
            "expand_question",
        }
        # every tool may ask about another day; none is required to
        assert all("as_of" in t.input_schema["properties"] for t in tools.values())
        assert all("as_of" not in t.input_schema.get("required", []) for t in tools.values())
        description = tools["search_provisions"].description or ""
        assert "law (Test regulations, zh)" in description
        assert "restricted" not in description
        assert tools["search_provisions"].input_schema["properties"]["match"]["enum"] == ["auto", "all", "any"]
        res = await server.call_tool("expand_question", {"seeds": ["DAM#第四条"], "question": "经办人员多久内要交档案"})
        data = res.structured_content or json.loads(res.content[0].text)
        assert "DAM@2024-12-01#第五条" in [h["citation"] for h in data["hits"]]
        res = await server.call_tool("read_provision", {"ref": "DAM#第六条之一"})
        return res

    res = asyncio.run(go())
    data = res.structured_content or json.loads(res.content[0].text)
    assert data["citation"] == "DAM@2024-12-01#第六条之一"
    assert data["notice"].startswith("Text in")


def test_source_file(client, texts):
    r = client.get("/api/source", params={"ref": "DAM@2024-12-01#第四条"}, headers=H)
    assert r.status_code == 200
    assert r.content == (texts / "law_v1.txt").read_bytes()
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert r.headers["etag"] == f'"{hashlib.sha256(r.content).hexdigest()}"'
    assert "DAM%402024-12-01.txt" in r.headers["content-disposition"]
    r = client.get("/api/source", params={"ref": "DAM", "as_of": "2026-08-01"}, headers=H)
    assert r.content == (texts / "law_v2.txt").read_bytes()
    r = client.get("/api/source", params={"ref": "OB2025"}, headers=H)
    assert r.headers["content-type"] == "text/markdown; charset=utf-8"
    assert client.get("/api/source", params={"ref": "SECRET"}, headers=H).status_code == 404
    assert client.get("/api/source", params={"ref": "SECRET"}, headers={**H, "X-Remote-Groups": "legal"}).content
    p = client.get("/p", params={"ref": "DAM#第一条", "as_of": "2025-02-01"}, headers=H).text
    assert "/api/source?ref=DAM%402024-12-01" in p


def test_source_file_missing_from_the_store(client, store):
    r = client.get("/api/source", params={"ref": "DAM@2024-12-01"}, headers=H)
    assert r.status_code == 500 and "missing" in r.json()["detail"]


def test_source_filename_with_a_slash(empty_db, conn, texts, monkeypatch, web_app):
    monkeypatch.setenv("CITATA_DSN", empty_db)
    load.add_corpus(conn, "std", "Standards", "en", "pg:english", "headings", needs_confirmation=False)
    load.load_version(conn, "std", "GB/T1", "A standard", texts / "paper.md", dt.date(2025, 1, 1))
    r = web_app().get("/api/source", params={"ref": "GB/T1"}, headers=H)
    assert r.status_code == 200
    assert r.headers["content-disposition"] == "inline; filename*=UTF-8''GB%2FT1%402025-01-01.md"


# ----------------------------------------------------------------------------------------------- production serving

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _rpc(client, method: str, params: dict, headers: dict):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return client.post("/mcp", json=body, headers={**MCP_HEADERS, **headers})


def _tool(client, name: str, args: dict, headers: dict) -> dict:
    r = _rpc(client, "tools/call", {"name": name, "arguments": args}, headers)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    if not result.get("isError"):
        result["data"] = result.get("structuredContent") or json.loads(result["content"][0]["text"])
    return result


def test_healthz(client, kb, monkeypatch):
    assert client.get("/healthz").json() == {"ok": True}  # no person needed
    monkeypatch.setenv("CITATA_DSN", kb + "_missing")
    assert client.get("/healthz").status_code == 503


def test_mcp_over_http(client):
    """Who asks comes from the proxy's headers; the date and session id from the harness's headers, not the tools."""
    who = {**H, "X-Citata-As-Of": "2025-06-30", "X-Citata-Session": "http-sess"}
    r = _rpc(client, "tools/list", {}, who)
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert set(tools) == {
        "search_provisions",
        "read_provision",
        "list_versions",
        "list_related",
        "check_quotes",
        "list_contents",
    }
    assert "ctx" not in json.dumps(tools["read_provision"]["inputSchema"])
    assert "restricted" not in json.dumps(tools)
    res = _tool(client, "read_provision", {"ref": "DAM#第四条"}, who)
    assert not res.get("isError") and res["data"]["citation"] == "DAM@2024-12-01#第四条"
    later = _tool(client, "read_provision", {"ref": "DAM#第四条"}, {**who, "X-Citata-As-Of": "2026-08-01"})
    assert later["data"]["citation"] == "DAM@2026-05-01#第四条"
    # read rules hold per caller
    assert _tool(client, "read_provision", {"ref": "SECRET#第一条"}, who)["isError"]
    legal = _tool(client, "read_provision", {"ref": "SECRET#第一条"}, {**who, "X-Remote-Groups": "legal"})
    assert not legal.get("isError")
    with connect(client.app.state.pool.conninfo) as conn:
        log = conn.execute("SELECT person FROM kb.access_log WHERE session_id = 'http-sess'").fetchall()
    assert log and {r["person"] for r in log} == {"reader"}


def test_mcp_over_http_refusals(client):
    bad_date = _tool(client, "read_provision", {"ref": "DAM#第四条"}, {**H, "X-Citata-As-Of": "June"})
    assert bad_date["isError"] and "X-Citata-As-Of" in bad_date["content"][0]["text"]
    # another host name than the allowed ones (DNS rebinding)
    r = _rpc(client, "tools/list", {}, {**H, "Host": "evil.example"})
    assert r.status_code in (400, 421)


def test_allowed_hosts(kb, monkeypatch, web_app):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.setenv("CITATA_ALLOWED_HOSTS", "kb.example.org")
    c = web_app()
    assert _rpc(c, "tools/list", {}, {**H, "Host": "kb.example.org"}).status_code == 200
    assert _rpc(c, "tools/list", {}, {**H, "Host": "kb.example.org:443"}).status_code == 200
    assert _rpc(c, "tools/list", {}, {**H, "Host": "localhost"}).status_code != 200


def test_proxy_secret(kb, monkeypatch, web_app):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.setenv("CITATA_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("CITATA_PROXY_SECRET", "s3cret")
    c = web_app()
    assert c.get("/api/corpora", headers=H).status_code == 401
    assert c.get("/api/corpora", headers={**H, "X-Citata-Proxy-Secret": "wrong"}).status_code == 401
    assert c.get("/api/corpora", headers={**H, "X-Citata-Proxy-Secret": "s3cret"}).status_code == 200
    assert _rpc(c, "tools/list", {}, H).status_code == 401
    assert _rpc(c, "tools/list", {}, {**H, "X-Citata-Proxy-Secret": "s3cret"}).status_code == 200
    assert c.get("/healthz").status_code == 200


def test_statement_timeout(kb, monkeypatch):
    from citata.db import pool

    monkeypatch.setenv("CITATA_STATEMENT_TIMEOUT", "100ms")
    with pool(kb, 1) as p, p.connection() as conn:
        with pytest.raises(psycopg.errors.QueryCanceled):
            conn.execute("SELECT pg_sleep(1)")
    monkeypatch.setenv("CITATA_STATEMENT_TIMEOUT", "1s; DROP TABLE x")
    with pytest.raises(ValueError, match="CITATA_STATEMENT_TIMEOUT"):
        pool(kb, 1)


def test_mcp_needs_a_person(client):
    assert _rpc(client, "tools/list", {}, {}).status_code == 401


def test_busy_is_503(client, monkeypatch):
    from psycopg_pool import PoolTimeout

    from citata.service import Service

    def stuck(*a, **k):
        raise PoolTimeout("no connection")

    monkeypatch.setattr(Service, "corpora", stuck)
    r = client.get("/api/corpora", headers=H)
    assert r.status_code == 503 and r.headers["retry-after"]
    monkeypatch.setattr(Service, "read_provision", stuck)
    res = _tool(client, "read_provision", {"ref": "DAM#第四条"}, H)
    assert res["isError"] and "busy" in res["content"][0]["text"]


def test_default_hosts_without_a_port(kb, monkeypatch, web_app):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.delenv("CITATA_ALLOWED_HOSTS", raising=False)
    c = web_app()
    for host in ("localhost", "127.0.0.1:8000", "[::1]"):
        assert _rpc(c, "tools/list", {}, {**H, "Host": host}).status_code == 200, host


def test_pool_size_setting(kb, monkeypatch):
    from citata.db import pool

    for bad in ("0", "ten"):
        monkeypatch.setenv("CITATA_DB_POOL", bad)
        with pytest.raises(ValueError, match="CITATA_DB_POOL"):
            pool(kb)


def test_mcp_without_expand(kb):
    """expand_question is a prototype: offered only when asked for."""
    with connect(kb) as conn:
        server = build(Session(person="agent-user", as_of=dt.date(2025, 6, 30)), conn)

        async def go():
            return {t.name for t in await server.list_tools()}

        assert "expand_question" not in asyncio.run(go())


def test_check_and_contents_over_mcp_and_api(client):
    who = {**H, "X-Citata-As-Of": "2025-06-30"}
    quotes = [{"ref": "DAM#第三条第二款", "quote": "遵守 保密纪律"}, {"ref": "DAM#第四条", "quote": "不存在"}]
    res = _tool(client, "check_quotes", {"quotes": quotes}, who)
    assert not res.get("isError")
    assert res["data"]["all_pass"] is False
    assert [c["quote_found"] for c in res["data"]["checks"]] == [True, False]
    api = client.post("/api/check", json={"quotes": quotes}, params={"as_of": "2025-06-30"}, headers=H)
    assert api.status_code == 200 and api.json() == res["data"]
    assert client.post("/api/check", json={"quotes": []}, headers=H).status_code == 422
    contents = _tool(client, "list_contents", {}, who)["data"]
    works = {w["cite_key"] for c in contents["corpora"] for w in c["works"]}
    assert "DAM" in works and "SECRET" not in works
    assert client.get("/api/contents", params={"as_of": "2025-06-30"}, headers=H).json() == contents


def test_a_tool_call_can_ask_about_another_day(client):
    """The session's date is the default; as_of on one call answers for that day, and the next call is back."""
    who = {**H, "X-Citata-As-Of": "2025-06-30"}
    later = _tool(client, "read_provision", {"ref": "DAM#第四条", "as_of": "2026-08-01"}, who)
    assert later["data"]["citation"] == "DAM@2026-05-01#第四条" and later["data"]["as_of"] == "2026-08-01"
    again = _tool(client, "read_provision", {"ref": "DAM#第四条"}, who)
    assert again["data"]["citation"] == "DAM@2024-12-01#第四条" and again["data"]["as_of"] == "2025-06-30"
    checked = _tool(client, "check_quotes", {"quotes": [{"ref": "DAM@2024-12-01#第四条"}], "as_of": "2026-08-01"}, who)
    assert checked["data"]["checks"][0]["in_force_on"] is False
    hits = _tool(client, "search_provisions", {"query": "移交 档案管理人员", "as_of": "2026-08-01"}, who)
    assert hits["data"]["hits"][0]["citation"].startswith("DAM@2026-05-01#")
    assert _tool(client, "list_versions", {"work": "DAM", "as_of": "not a day"}, who)["isError"]
