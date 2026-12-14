import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from citata import browse, load
from citata.db import connect
from citata.web import app

H = {"X-Remote-User": "librarian", "X-Remote-Groups": "kb_admin"}
AS_OF = {"as_of": "2026-08-01"}


@pytest.fixture
def browser(kb, monkeypatch):
    """The web app on the shared knowledge base, browsing open to the group kb_admin."""
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.setenv("CITATA_BROWSE_GROUP", "kb_admin")
    monkeypatch.delenv("CITATA_DEV_PERSON", raising=False)
    return TestClient(app())


def _id(page: str, path: str) -> int:
    """The provision_id a page links to for a path."""
    m = re.search(r"/browse/provision\?id=(\d+)[^>]*>" + re.escape(path) + "<", page)
    assert m, path
    return int(m.group(1))


def test_off_unless_a_group_is_named(kb, monkeypatch):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.delenv("CITATA_BROWSE_GROUP", raising=False)
    c = TestClient(app())
    assert c.get("/browse", headers=H).status_code == 404
    monkeypatch.setenv("CITATA_BROWSE_GROUP", "all")
    assert c.get("/browse", headers={"X-Remote-User": "anyone"}).status_code == 200


def test_only_the_named_group(browser):
    assert browser.get("/browse", headers={"X-Remote-User": "reader"}).status_code == 403
    assert browser.get("/browse").status_code == 401


def test_corpora_follow_read_rules(browser):
    page = browser.get("/browse", headers=H).text
    assert "Test regulations" in page and "restricted" not in page
    page = browser.get("/browse", headers={**H, "X-Remote-Groups": "kb_admin,legal"}).text
    assert "restricted" in page
    assert browser.get("/browse/corpus", params={"key": "restricted"}, headers=H).status_code == 404
    assert browser.get("/browse/work", params={"key": "SECRET"}, headers=H).status_code == 404


def test_corpus_and_work(browser):
    page = browser.get("/browse/corpus", params={"key": "law", **AS_OF}, headers=H).text
    assert "DAM" in page and "电子档案" in page and "数字档案" in page  # the synonym
    page = browser.get("/browse/work", params={"key": "DAM", **AS_OF}, headers=H).text
    assert "2024-12-01" in page and "2026-05-01" in page and "superseded" in page
    assert "/browse/diff?key=DAM&amp;old=2024-12-01&amp;new=2026-05-01" in page


def test_version_outline_and_source(browser):
    params = {"key": "DAM", "date": "2024-12-01", **AS_OF}
    page = browser.get("/browse/version", params=params, headers=H).text
    assert "第六条" in page and "<details open>" in page
    assert "A fresh split of the original file gives the stored provisions" in page
    page = browser.get("/browse/version", params={**params, "view": "source"}, headers=H).text
    assert 'class="tag heading"' in page and 'class="tag provision"' in page
    assert browser.get("/browse/version", params={**params, "date": "2020-01-01"}, headers=H).status_code == 404


def test_provision(browser):
    page = browser.get("/browse/version", params={"key": "WH1", "date": "2025-03-01"}, headers=H).text
    pid = _id(page, "3.1.2")
    page = browser.get("/browse/provision", params={"id": pid}, headers=H).text
    assert "WH1@2025-03-01#3.1.2" in page
    assert "interprets (outgoing)" in page and "DAM@2024-12-01#第六条" in page
    assert "R-17" in page  # the external link
    assert "Not indexed" not in page and "weight A is the heading path" in page


def test_provision_pairs_in_other_versions(browser):
    page = browser.get("/browse/version", params={"key": "DAM", "date": "2024-12-01"}, headers=H).text
    page = browser.get("/browse/provision", params={"id": _id(page, "第六条")}, headers=H).text
    assert "The same article in other versions" in page and "2026-05-01" in page
    assert "interprets (incoming)" in page


def test_diff(browser):
    params = {"key": "DAM", "old": "2024-12-01", "new": "2026-05-01"}
    page = browser.get("/browse/diff", params=params, headers=H).text
    assert '<del title="U+' in page or '<ins title="U+' in page
    assert "unchanged" in page
    everything = browser.get("/browse/diff", params={**params, "all": 1}, headers=H).text
    assert everything.count("<tr>") > page.count("<tr>")
    backwards = {"key": "DAM", "old": "2026-05-01", "new": "2024-12-01"}
    assert browser.get("/browse/diff", params=backwards, headers=H).status_code == 404


def test_explain(browser):
    q = {"q": "电子档案", "corpus": "law", "as_of": "2025-06-30"}
    page = browser.get("/browse/search", params=q, headers=H).text
    assert "数字档案" in page and "synonym" in page  # the word is widened by its synonym
    assert "电子 | 子档 | 档案" in page  # cjk_bigram cuts the word into overlapping pairs
    assert "ts_rank_cd" in page and "DAM@2024-12-01#第六条" in page and "every word" in page
    # As kb_search does: any word when no provision has every word.
    page = browser.get("/browse/search", params={**q, "q": "电子档案 飞机"}, headers=H).text
    assert "any word (no provision has every word)" in page and "DAM@2024-12-01#第六条" in page


def test_explain_against_a_provision(browser):
    page = browser.get("/browse/version", params={"key": "DAM", "date": "2026-05-01"}, headers=H).text
    pid = _id(page, "第四条")
    page = browser.get("/browse/search", params={"q": "移交 不存在的词", "pid": pid, **AS_OF}, headers=H).text
    assert "no match" in page and "matches" in page
    assert "any word (no provision has every word)" in page and "This provision is hit" in page
    page = browser.get("/browse/search", params={"q": "开放 不存在的词", "pid": pid, **AS_OF}, headers=H).text
    assert "This provision is not found: 开放, 不存在的词 do not match it." in page
    page = browser.get("/browse/search", params={"q": "移交", "pid": pid, **AS_OF}, headers=H).text
    assert "This provision is hit" in page
    # Another corpus chosen: the provision's own is explained too.
    page = browser.get("/browse/search", params={"q": "移交", "pid": pid, "corpus": "std", **AS_OF}, headers=H).text
    assert "This provision is hit" in page and "<h2>std" in page
    # The same provision before its version is in force.
    page = browser.get("/browse/search", params={"q": "移交", "pid": pid, "as_of": "2025-06-30"}, headers=H).text
    assert "is not in force on 2025-06-30" in page


def test_pages_escape_the_query(browser):
    page = browser.get("/browse/search", params={"q": "<script>x</script>"}, headers=H).text
    assert "<script>x" not in page


def test_drafts_are_shown(empty_db, law_conn, load_dam, monkeypatch):
    load_dam(law_conn, "law_v1.txt", dt.date(2024, 12, 1), effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    load_dam(law_conn, "law_v2.txt", dt.date(2026, 5, 1))  # loaded, not confirmed
    monkeypatch.setenv("CITATA_DSN", empty_db)
    monkeypatch.setenv("CITATA_BROWSE_GROUP", "all")
    c = TestClient(app())
    h = {"X-Remote-User": "librarian"}
    page = c.get("/browse/work", params={"key": "DAM"}, headers=h).text
    assert 'class="tag draft"' in page
    page = c.get("/browse/version", params={"key": "DAM", "date": "2026-05-01"}, headers=h).text
    assert 'class="tag draft"' in page
    pid = _id(page, "第四条")
    page = c.get("/browse/search", params={"q": "移交", "pid": pid, "as_of": "2026-08-01"}, headers=h).text
    assert "(it is a draft)" in page
    source = c.get("/browse/source", params={"key": "DAM", "date": "2026-05-01"}, headers=h)
    assert source.status_code == 200 and "移交" in source.text
    # Drafts stay out of the five tools.
    assert "2026-05-01" not in str(c.get("/api/versions", params={"work": "DAM"}, headers=h).json())


def test_a_renamed_version_is_shown_under_its_own_title(empty_db, law_conn, texts, monkeypatch):
    for title, file, day in (
        ("示例暂行办法", "law_v1.txt", dt.date(2024, 12, 1)),
        ("示例办法", "law_v2.txt", dt.date(2026, 5, 1)),
    ):
        load.load_version(law_conn, "law", "REN", title, texts / file, day, effective_from=day)
    load.confirm(law_conn, "REN", dt.date(2024, 12, 1), "librarian")  # the later one stays a draft
    monkeypatch.setenv("CITATA_DSN", empty_db)
    monkeypatch.setenv("CITATA_BROWSE_GROUP", "all")
    c = TestClient(app())

    def page(path: str, **params) -> str:
        r = c.get(path, params=params, headers={"X-Remote-User": "librarian"})
        assert r.status_code == 200, r.text
        return r.text

    assert "<h1>示例办法 " in page("/browse/version", key="REN", date="2026-05-01")
    assert "<h1>示例暂行办法 → 示例办法: " in page("/browse/diff", key="REN", old="2024-12-01", new="2026-05-01")
    assert "<h1>示例暂行办法 " in page("/browse/work", key="REN")
    assert "<td>示例暂行办法</td>" in page("/browse/corpus", key="law")


def test_a_provision_not_in_the_index(empty_db, law_conn, load_dam, monkeypatch):
    load_dam(law_conn, "law_v1.txt", dt.date(2024, 12, 1), effective_from=dt.date(2025, 1, 1))
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    pid = law_conn.execute("SELECT provision_id FROM kb.provision WHERE path = '第四条'").fetchone()["provision_id"]
    law_conn.execute("DELETE FROM kb.search_doc WHERE provision_id = %s", (pid,))  # derived data: a reindex is due
    monkeypatch.setenv("CITATA_DSN", empty_db)
    monkeypatch.setenv("CITATA_BROWSE_GROUP", "all")
    c, h = TestClient(app()), {"X-Remote-User": "librarian"}
    page = c.get("/browse/search", params={"q": "移交", "pid": pid, "as_of": "2025-06-30"}, headers=h).text
    assert "is not in the search index" in page and "does not match" not in page
    assert "Not indexed" in c.get("/browse/provision", params={"id": pid}, headers=h).text
    assert '<td class="no">' in c.get("/browse", headers=h).text  # indexed differs from stored


def test_a_tokenizer_this_database_cannot_search(empty_db, law_conn, load_dam, monkeypatch):
    """The corpus's tokenizer was changed by hand to one with no index here: the pages say so."""
    url = "javascript:alert(1)"
    load_dam(law_conn, "law_v1.txt", dt.date(2024, 12, 1), effective_from=dt.date(2025, 1, 1), source_url=url)
    load.confirm(law_conn, "DAM", dt.date(2024, 12, 1), "librarian")
    law_conn.execute("UPDATE kb.corpus SET tokenizer = 'pdb:jieba' WHERE corpus_key = 'law'")
    pid = law_conn.execute("SELECT provision_id FROM kb.provision WHERE path = '第四条'").fetchone()["provision_id"]
    monkeypatch.setenv("CITATA_DSN", empty_db)
    monkeypatch.setenv("CITATA_BROWSE_GROUP", "all")
    c, h = TestClient(app()), {"X-Remote-User": "librarian"}
    said = "no index for the tokenizer"
    for path, params in (
        ("/browse/provision", {"id": pid}),
        ("/browse/version", {"key": "DAM", "date": "2024-12-01"}),
        ("/browse/search", {"q": "移交", "pid": pid, "as_of": "2025-06-30"}),
        ("/browse/search", {"q": "移交", "as_of": "2025-06-30"}),
    ):
        page = c.get(path, params=params, headers=h)
        assert page.status_code == 200 and said in page.text, path
    # The rows left in the other index do not count as indexed.
    assert '<td class="no">0</td>' in c.get("/browse", headers=h).text
    # A source URL that is not a web address is shown, not linked.
    page = c.get("/browse/work", params={"key": "DAM"}, headers=h).text
    assert url in page and f'href="{url}"' not in page


def test_the_empty_explain_form_is_logged(browser, kb):
    browser.get("/browse/search", headers={**H, "X-Remote-User": "form-person"})
    with connect(kb) as conn:
        row = conn.execute("SELECT detail FROM kb.access_log WHERE person = 'form-person'").fetchone()
    assert row is not None and row["detail"]["page"] == "explain"


def test_browsing_is_logged(browser, kb):
    browser.get("/browse/work", params={"key": "DAM"}, headers={**H, "X-Remote-User": "logged-person"})
    with connect(kb) as conn:
        row = conn.execute(
            "SELECT action, detail FROM kb.access_log WHERE person = 'logged-person' ORDER BY log_id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    assert row["action"] == "browse" and row["detail"] == {"page": "work", "work": "DAM"}


def test_source_out_of_step_with_the_profile(empty_db, law_conn, load_dam, store, monkeypatch):
    load_dam(law_conn, "law_v1.txt", dt.date(2024, 12, 1), effective_from=dt.date(2025, 1, 1))
    monkeypatch.setenv("CITATA_DSN", empty_db)
    monkeypatch.setenv("CITATA_BROWSE_GROUP", "all")
    for f in store.rglob("*"):
        if f.is_file():
            f.chmod(0o600)
            f.unlink()
    page = TestClient(app()).get(
        "/browse/version", params={"key": "DAM", "date": "2024-12-01"}, headers={"X-Remote-User": "x"}
    )
    assert page.status_code == 200 and "Source file:" in page.text


def test_outline():
    rows = [
        {"heading_path": "", "path": "a"},
        {"heading_path": "第一章 / 第一节", "path": "b"},
        {"heading_path": "第一章", "path": "c"},  # after the section, directly under the chapter: stays in order
        {"heading_path": "第二章", "path": "d"},
        {"heading_path": "第一章", "path": "e"},  # a heading that comes back is a new node
    ]

    def flat(node):
        return [
            i["provision"]["path"] if "provision" in i else (i["node"]["title"], flat(i["node"])) for i in node["items"]
        ]

    tree = browse.outline(rows)
    assert flat(tree) == ["a", ("第一章", [("第一节", ["b"]), "c"]), ("第二章", ["d"]), ("第一章", ["e"])]
    assert tree["count"] == 1 and tree["items"][1]["node"]["count"] == 1


def test_inline_diff():
    assert browse.inline_diff("应当在三十日内移交", "应当在六十日内移交") == [
        ("=", "应当在"),
        ("-", "三"),
        ("+", "六"),
        ("=", "十日内移交"),
    ]
    assert browse.inline_diff("", "新") == [("+", "新")]
