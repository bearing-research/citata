import asyncio
import datetime as dt
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from citata import load
from citata.db import connect
from citata.mcp_server import build
from citata.service import Session
from citata.web import app


@pytest.fixture
def client(kb, monkeypatch):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.delenv("CITATA_DEV_PERSON", raising=False)
    return TestClient(app())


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
    assert r == {"resolves": True, "citation": "DAM@2026-05-01#第一条"}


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
        _mcp_tools(build(Session(person="agent-user", as_of=dt.date(2025, 6, 30), session_id="sess"), conn))


def _mcp_tools(server):
    async def go():
        tools = {t.name: t for t in await server.list_tools()}
        assert set(tools) == {"kb_search", "kb_expand", "kb_get", "kb_versions", "kb_related"}
        assert "as_of" not in json.dumps(tools["kb_expand"].input_schema)
        description = tools["kb_search"].description or ""
        assert "law (Test regulations, zh)" in description
        assert "restricted" not in description
        assert "as_of" not in json.dumps(tools["kb_search"].input_schema)
        assert tools["kb_search"].input_schema["properties"]["match"]["enum"] == ["auto", "all", "any"]
        res = await server.call_tool("kb_expand", {"seeds": ["DAM#第四条"], "question": "经办人员多久内要交档案"})
        data = res.structured_content or json.loads(res.content[0].text)
        assert "DAM@2024-12-01#第五条" in [h["citation"] for h in data["hits"]]
        res = await server.call_tool("kb_get", {"ref": "DAM#第六条之一"})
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


def test_source_filename_with_a_slash(empty_db, conn, texts, monkeypatch):
    monkeypatch.setenv("CITATA_DSN", empty_db)
    load.add_corpus(conn, "std", "Standards", "en", "pg:english", "headings", needs_confirmation=False)
    load.load_version(conn, "std", "GB/T1", "A standard", texts / "paper.md", dt.date(2025, 1, 1))
    r = TestClient(app()).get("/api/source", params={"ref": "GB/T1"}, headers=H)
    assert r.status_code == 200
    assert r.headers["content-disposition"] == "inline; filename*=UTF-8''GB%2FT1%402025-01-01.md"
