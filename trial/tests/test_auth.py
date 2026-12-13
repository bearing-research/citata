import logging
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from citata_trial import auth, i18n, store
from citata_trial.web import create_app


def test_invite_works_once(settings, trial_conn, signed_in):
    c = signed_in()
    assert c.get("/").status_code == 200
    t = auth.add_tester(trial_conn, "李四")
    code = auth.invite(trial_conn, t["tester_id"])
    auth.redeem(trial_conn, code)
    try:
        auth.redeem(trial_conn, code)
    except auth.AuthError:
        pass
    else:
        raise AssertionError("an invite worked twice")


def test_new_invite_voids_the_old_one(trial_conn):
    t = auth.add_tester(trial_conn, "王五")
    old = auth.invite(trial_conn, t["tester_id"])
    new = auth.invite(trial_conn, t["tester_id"])
    try:
        auth.redeem(trial_conn, old)
    except auth.AuthError:
        pass
    else:
        raise AssertionError("an earlier invite still worked")
    assert auth.redeem(trial_conn, new)


def test_codes_count_up(trial_conn):
    assert [auth.add_tester(trial_conn, n)["code"] for n in ("甲", "乙")] == ["t01", "t02"]


def test_pages_need_sign_in(settings, signed_in):
    c = signed_in()
    c.cookies.clear()
    r = c.get("/")
    assert r.status_code == 401 and "邀请链接" in r.text
    assert c.post("/invite/nonsense").status_code == 401


def test_opening_an_invite_link_does_not_use_it(trial_conn, signed_in):
    c = signed_in()
    t = auth.add_tester(trial_conn, "预览")
    code = auth.invite(trial_conn, t["tester_id"])
    assert "登录" in c.get(f"/invite/{code}").text  # a link preview
    assert auth.redeem(trial_conn, code)


def test_switched_off_tester_is_signed_out(trial_conn, signed_in):
    c = signed_in()
    auth.set_active(trial_conn, c.tester["tester_id"], False)
    assert c.get("/").status_code == 401


def test_admin_only(signed_in):
    assert signed_in().get("/admin").status_code == 403
    admin = signed_in(name="管理员", admin=True)
    r = admin.post("/admin/testers", data={"name": "赵六"}, follow_redirects=False)
    assert r.status_code == 303 and "invite" not in r.headers["location"]
    page = admin.get("/admin").text
    assert "http://testserver/invite/" in page and page.count("赵六") == 1
    again = admin.get("/admin").text  # a reload shows the list again, not the link, and adds no one
    assert "http://testserver/invite/" not in again and again.count("赵六") == 1


def test_cross_site_post_refused(signed_in):
    c = signed_in()
    r = c.post("/search", data={"text": "档案"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_blank_input_is_refused(signed_in):
    c = signed_in()
    assert c.post("/ask", data={"text": "   "}).status_code == 422
    assert c.post("/search", data={"text": "档案", "question": "  "}).status_code == 200
    assert c.post("/search", data={"text": "  "}).status_code == 422


def test_both_languages_have_every_message():
    zh, en = i18n.MESSAGES["zh"], i18n.MESSAGES["en"]
    assert zh.keys() == en.keys()
    assert i18n.SITE_DEFAULTS["zh"].keys() == i18n.SITE_DEFAULTS["en"].keys()
    used = set()
    for f in (Path(i18n.__file__).parent / "templates").glob("*.html"):
        used |= set(re.findall(r"""\bt\(\s*'([a-z_]+\.[a-z_]+)'\s*[,)]""", f.read_text(encoding="utf-8")))
    assert used and used <= zh.keys()
    codes = [f"grade.{k}.{c}" for k, cs in store.GRADES.items() for c in cs]
    codes += [f"rating.{r}" for r in store.RATINGS] + [f"outcome.{o}" for o in store.OUTCOMES]
    codes += [f"judge.{k}" for k in store.GRADES]
    assert set(codes) <= zh.keys()


@pytest.mark.parametrize(
    ("setting", "langs", "expected"),
    [
        ("auto", ["zh", "zh"], "zh"),
        ("auto", ["zh", "en"], "en"),
        ("auto", [], "en"),
        ("zh", ["en"], "zh"),
        ("en", ["zh"], "en"),
    ],
)
def test_language_follows_the_corpora(setting, langs, expected):
    assert i18n.choose(setting, langs) == expected


def test_pages_in_english(settings, signed_in):
    c = signed_in(settings=replace(settings, lang="en"))
    home = c.get("/").text
    assert 'lang="en"' in home and "What would you like to ask?" in home and "问答" not in home
    assert "Documents held" in c.get("/kb").text
    assert c.post("/ask", data={"text": "  "}).json() == {"detail": "Please fill this in"}


def test_pages_in_chinese_for_a_chinese_knowledge_base(signed_in):
    home = signed_in().get("/").text  # auto, and the test knowledge base is Chinese only
    assert 'lang="zh-CN"' in home and "问答" in home


def test_health_check_needs_no_sign_in(settings):
    with TestClient(create_app(settings)) as c:
        r = c.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True, "down": []}


def test_health_check_reports_a_database_down(settings):
    bad = replace(settings, kb_dsn="postgresql://nobody@127.0.0.1:1/none", lang="zh")
    with TestClient(create_app(bad)) as c:
        r = c.get("/healthz")
    assert r.status_code == 503 and r.json() == {"ok": False, "down": ["citata"]}


def test_health_checks_stay_out_of_the_access_log():
    from citata_trial.cli import NotHealth

    def record(path: str) -> logging.LogRecord:
        args = ("127.0.0.1:5000", "GET", path, "1.1", 200)
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', args, None)

    f = NotHealth()
    assert not f.filter(record("/healthz")) and f.filter(record("/q/1"))
