from citata_trial import auth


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
