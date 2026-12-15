"""The ingestion ledger: fetches, conversions, hand edits and builds recorded in vestigo, linked from each version."""

from __future__ import annotations

import datetime as dt
import html

import psycopg
import pytest

from citata import load, provenance

DAY = dt.date(2024, 12, 1)


@pytest.fixture
def law_html(texts) -> bytes:
    """The test regulation as an HTML page, one paragraph a line, as a site might publish it."""
    lines = (texts / "law_v1.txt").read_text(encoding="utf-8").splitlines()
    body = "".join(f"<p>{html.escape(line)}</p>" for line in lines if line.strip())
    return f'<html><head><meta charset="utf-8"></head><body><main>{body}</main></body></html>'.encode()


def converted(ledger, law_html, web_files, tmp_path):
    """Fetch the page, convert it as a load would, and write the converted text to a file; returns (fetch ref, path)."""
    ref, _ = provenance.fetch(ledger, web_files.put("law.html", law_html), "fetcher")
    src = tmp_path / "law.html"
    src.write_bytes(law_html)
    from citata.convert import convert

    text = tmp_path / "law.txt"
    text.write_text(convert(src).text, encoding="utf-8")
    return ref, text


def version_row(conn, day=DAY):
    return load._version(conn, "DAM", day)


def test_fetch_records_the_url_time_status_and_who(ledger, web_files):
    url = web_files.put("a.txt", b"hello")
    ref, got = provenance.fetch(ledger, url, "alice")
    assert got.data == b"hello"
    assert ref.sha256 == provenance.sha256(b"hello")
    t = provenance.trace(ledger, ref)
    assert t["step"] == "fetch" and t["by"] == "alice"
    assert t["params"]["url"] == url and t["params"]["final_url"] == url and t["params"]["status"] == 200
    assert t["params"]["name"] == "a.txt"
    assert dt.datetime.fromisoformat(t["params"]["fetched_at"]).tzinfo is not None
    # Each fetch of a URL is a new version of one id; the same bytes are stored once by the ledger.
    again, _ = provenance.fetch(ledger, url, "bob")
    assert again.id == ref.id and again.version == ref.version + 1
    assert provenance.read(ledger, again) == b"hello"


def test_fetch_sends_a_url_outside_ascii_percent_encoded(ledger, web_files):
    url = web_files.put("条例 2.txt", b"text")
    ref, got = provenance.fetch(ledger, url + "?title=第一条", "alice")
    assert got.data == b"text"
    assert provenance.trace(ledger, ref)["params"]["url"] == url + "?title=第一条"  # recorded as given
    assert provenance.request_url("https://例子.cn/a%20b/条?x=1#f") == ("https://xn--fsqu00a.cn/a%20b/%E6%9D%A1?x=1")
    assert provenance.request_url("http://[::1]:8080/页") == "http://[::1]:8080/%E9%A1%B5"
    assert got.final_url == url + "?title=第一条" and provenance.file_name(got) == "条例 2.txt"
    assert provenance.request_url("http://h/a[1]|b?q='x'&e=") == "http://h/a[1]|b?q=%27x%27&e="
    assert provenance.request_url("http://h/x?") == "http://h/x?"
    for bad in ("http://[::1/x", "http://[abc]/x", "https://faß.de/x"):
        with pytest.raises(provenance.FetchError):
            provenance.request_url(bad)


def test_fetch_refuses_errors_and_other_schemes(ledger, web_files):
    with pytest.raises(provenance.FetchError, match="404"):
        provenance.fetch(ledger, web_files.url("missing.html"), "alice")
    with pytest.raises(provenance.FetchError, match="only http"):
        provenance.fetch(ledger, "file:///etc/hostname", "alice")


def test_a_load_from_a_fetched_page_traces_back_to_its_url(law_conn, ledger, law_html, web_files, tmp_path):
    ref, text = converted(ledger, law_html, web_files, tmp_path)
    origin = provenance.Origin([str(ref)])
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", text, DAY, origin=origin, ledger=ledger, by="carol")
    v = version_row(law_conn)
    assert v["loaded_by"] == "carol"
    assert v["source_url"] == web_files.url("law.html")  # from the fetch, since none was given
    t = provenance.trace(ledger, v["ledger_ref"])
    assert t["step"] == "convert" and t["sha256"] == v["source_hash"]
    assert [i["step"] for i in t["inputs"]] == ["fetch"]
    assert provenance.origin_summary(t) == {
        "kind": "fetched",
        "edited_by_hand": False,
        "urls": [web_files.url("law.html")],
    }
    # Pinned once loaded: the ledger keeps the text and what it was made from.
    r = provenance.ref_of(ledger, v["ledger_ref"])
    assert [x["holder"] for x in ledger.retention_roots(r.id, r.version, kind="pin")] == ["citata DAM@2024-12-01"]
    assert provenance.check_loaded(law_conn, ledger) == ([], [])


def test_a_hand_correction_is_an_edit_with_its_diff(law_conn, ledger, law_html, web_files, tmp_path):
    _, text = converted(ledger, law_html, web_files, tmp_path)
    fixed = tmp_path / "law_fixed.txt"
    fixed.write_text(text.read_text(encoding="utf-8").replace("制定本办法", "制定本规定"), encoding="utf-8")
    # The original given as a file: found as the fetch by its bytes.
    src = tmp_path / "law.html"
    origin = provenance.Origin([str(src)], note="the site's text has a typo")
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", fixed, DAY, origin=origin, ledger=ledger, by="dave")
    t = provenance.trace(ledger, version_row(law_conn)["ledger_ref"])
    assert t["step"] == "edit" and t["by"] == "dave" and t["params"]["note"] == "the site's text has a typo"
    assert t["inputs"][0]["step"] == "convert" and t["inputs"][0]["inputs"][0]["step"] == "fetch"
    s = provenance.origin_summary(t)
    assert s["kind"] == "fetched" and s["edited_by_hand"]
    (diff,) = provenance.edits(ledger, t)
    assert "by dave" in diff and "-第一条" in diff and "+第一条" in diff and "制定本规定" in diff


def test_a_file_no_fetch_recorded_is_supplied_by_the_loader(law_conn, ledger, texts):
    origin = provenance.Origin([str(texts / "law_v1.txt")])
    load.load_version(
        law_conn, "law", "DAM", "示例档案管理办法", texts / "law_v1.txt", DAY, origin=origin, ledger=ledger, by="erin"
    )
    t = provenance.trace(ledger, version_row(law_conn)["ledger_ref"])
    assert t["step"] == "file" and t["by"] == "erin" and t["params"]["name"] == "law_v1.txt"
    assert provenance.origin_summary(t) == {"kind": "supplied", "edited_by_hand": False, "urls": []}


def test_a_load_without_an_origin_is_still_recorded(law_conn, ledger, texts):
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", texts / "law_v1.txt", DAY, ledger=ledger)
    v = version_row(law_conn)
    assert provenance.trace(ledger, v["ledger_ref"])["step"] == "file"
    assert v["loaded_by"]  # the login


def test_a_built_text_names_its_script_and_inputs(law_conn, ledger, texts, tmp_path, web_files):
    a, _ = provenance.fetch(ledger, web_files.put("v1.txt", (texts / "law_v1.txt").read_bytes()), "f")
    b, _ = provenance.fetch(ledger, web_files.put("amend.txt", b"amendment"), "f")
    script = tmp_path / "build.py"
    script.write_text("print('consolidate')\n")
    origin = provenance.Origin([str(a), str(b)], script=str(script), note="consolidated")
    load.load_version(
        law_conn, "law", "DAM", "示例档案管理办法", texts / "law_v1.txt", DAY, origin=origin, ledger=ledger
    )
    t = provenance.trace(ledger, version_row(law_conn)["ledger_ref"])
    assert t["step"] == "build" and t["params"]["script_name"] == "build.py"
    assert [i["step"] for i in t["inputs"]] == ["fetch", "fetch", "file"]
    assert provenance.origin_summary(t)["kind"] == "built"


def test_an_origin_that_does_not_hold_together_is_refused(law_conn, ledger, texts):
    f = str(texts / "law_v1.txt")
    with pytest.raises(provenance.LedgerError, match="one --from"):
        load.load_version(
            law_conn, "law", "DAM", "t", texts / "law_v1.txt", DAY, origin=provenance.Origin([f, f]), ledger=ledger
        )
    with pytest.raises(provenance.LedgerError, match="needs the files"):
        load.load_version(
            law_conn, "law", "DAM", "t", texts / "law_v1.txt", DAY, origin=provenance.Origin(script=f), ledger=ledger
        )
    with pytest.raises(provenance.LedgerError, match="no such finished version"):
        load.load_version(
            law_conn, "law", "DAM", "t", texts / "law_v1.txt", DAY, origin=provenance.Origin(["x@v=9"]), ledger=ledger
        )


def test_an_origin_needs_a_ledger(law_conn, texts):
    with pytest.raises(provenance.LedgerError, match="needs the ingestion ledger"):
        load.load_version(
            law_conn,
            "law",
            "DAM",
            "t",
            texts / "law_v1.txt",
            DAY,
            origin=provenance.Origin([str(texts / "law_v1.txt")]),
        )


def test_a_refused_load_leaves_its_record_and_no_version(law_conn, ledger, texts):
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", texts / "law_v1.txt", DAY, ledger=ledger)
    with pytest.raises(psycopg.errors.UniqueViolation):
        load.load_version(law_conn, "law", "DAM", "示例档案管理办法", texts / "law_v2.txt", DAY, ledger=ledger)
    n = law_conn.execute("SELECT count(*) AS n FROM kb.version").fetchone()["n"]
    assert n == 1
    assert provenance.check_loaded(law_conn, ledger) == ([], [])


def test_verify_finds_a_lost_pin_and_repins(law_conn, ledger, texts):
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", texts / "law_v1.txt", DAY, ledger=ledger)
    ref = provenance.ref_of(ledger, version_row(law_conn)["ledger_ref"])
    ledger.release(ref.id, ref.version, kind="pin", holder=provenance.holder("DAM", DAY))
    (problem,), _ = provenance.check_loaded(law_conn, ledger)
    assert "not pinned" in problem
    assert provenance.check_loaded(law_conn, ledger, repin=True) == ([], [f"DAM@2024-12-01: {ref}"])
    assert provenance.check_loaded(law_conn, ledger) == ([], [])


def test_the_guards_keep_the_ledger_as_written(law_conn, ledger, texts):
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", texts / "law_v1.txt", DAY, ledger=ledger)
    ref = provenance.ref_of(ledger, version_row(law_conn)["ledger_ref"])
    with pytest.raises(psycopg.errors.TriggeredActionException):
        law_conn.execute(
            "UPDATE ledger.artifact_versions SET principal = 'someone else' WHERE id = %s AND version = %s",
            (ref.id, ref.version),
        )
    with pytest.raises(psycopg.errors.TriggeredActionException):
        law_conn.execute("DELETE FROM ledger.artifact_versions WHERE id = %s AND version = %s", (ref.id, ref.version))
    with pytest.raises(ValueError, match="held"):
        ledger.delete_artifact(ref.id, ref.version)


def test_the_ledger_needs_its_directory_and_schema(empty_db, tmp_path, monkeypatch):
    monkeypatch.delenv(provenance.LEDGER_ENV, raising=False)
    with pytest.raises(provenance.LedgerError, match="CITATA_LEDGER"):
        provenance.open_ledger(dsn=empty_db)
    with pytest.raises(provenance.LedgerError, match="citata init"):
        provenance.open_ledger(tmp_path / "l", dsn=empty_db)


def test_a_page_without_a_suffix_is_named_for_its_type(law_html, web_files):
    # as an ASP.NET page answers: a name with no document suffix, the type in its header
    got = provenance.Fetched(
        law_html,
        web_files.url("default.aspx"),
        200,
        {"content-type": "text/html; charset=utf-8"},
        dt.datetime.now(dt.UTC),
    )
    assert provenance.file_name(got) == "default.aspx.html"
    assert (
        provenance.file_name(
            provenance.Fetched(b"", "https://x.org/a.pdf", 200, {"content-type": "text/html"}, got.fetched_at)
        )
        == "a.pdf"
    )


def test_a_converted_record_is_not_converted_again(law_conn, ledger, law_html, web_files, tmp_path):
    ref, text = converted(ledger, law_html, web_files, tmp_path)
    conv = provenance.record_origin(ledger, provenance.Origin([str(ref)]), text.read_bytes(), "law.txt", "x").ref
    assert provenance.trace(ledger, conv)["step"] == "convert"
    origin = provenance.Origin([str(conv)])
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", text, DAY, origin=origin, ledger=ledger)
    assert version_row(law_conn)["ledger_ref"] == str(conv)  # the same text: no new conversion, no edit


def test_an_original_that_cannot_be_converted_is_refused(law_conn, ledger, texts, tmp_path):
    bad = tmp_path / "law.pdf"
    bad.write_bytes(b"not a pdf")
    origin = provenance.Origin([str(bad)], root="main")  # a root element applies to HTML only
    with pytest.raises(provenance.LedgerError, match="law.pdf"):
        load.load_version(law_conn, "law", "DAM", "t", texts / "law_v1.txt", DAY, origin=origin, ledger=ledger)


def test_save_never_writes_over_other_content(tmp_path):
    f = provenance.Fetched(b"a", "http://x/a", 200, {}, dt.datetime.now(dt.UTC))
    out = tmp_path / "a"
    assert provenance.save(f, out) and provenance.save(f, out)
    out.write_bytes(b"b")
    assert not provenance.save(f, out) and out.read_bytes() == b"b"


def test_every_step_of_a_loaded_text_is_kept(law_conn, ledger, law_html, web_files, tmp_path):
    """Not only the text: the download and the conversion under it cannot be deleted either."""
    _, text = converted(ledger, law_html, web_files, tmp_path)
    fixed = tmp_path / "law_fixed.txt"
    fixed.write_text(text.read_text(encoding="utf-8").replace("制定本办法", "制定本规定"), encoding="utf-8")
    origin = provenance.Origin([str(tmp_path / "law.html")])
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", fixed, DAY, origin=origin, ledger=ledger)
    steps = provenance.chain(ledger, version_row(law_conn)["ledger_ref"])
    assert [provenance.step_kind(provenance._spec(v)["executor"]) for v in steps] == ["edit", "convert", "fetch"]
    for v in steps:
        with pytest.raises(ValueError, match="held"):
            ledger.delete_artifact(v.id, v.version)
        with pytest.raises(psycopg.errors.TriggeredActionException):
            law_conn.execute("DELETE FROM ledger.artifact_versions WHERE id = %s AND version = %s", (v.id, v.version))
    assert provenance.check_loaded(law_conn, ledger) == ([], [])


def test_verify_finds_a_missing_step(law_conn, ledger, law_html, web_files, tmp_path):
    ref, text = converted(ledger, law_html, web_files, tmp_path)
    origin = provenance.Origin([str(ref)])
    load.load_version(law_conn, "law", "DAM", "示例档案管理办法", text, DAY, origin=origin, ledger=ledger)
    h = provenance.holder("DAM", DAY)
    ledger.release(ref.id, ref.version, kind="pin", holder=h)
    ledger.delete_artifact(ref.id, ref.version)  # possible only once its pin is released
    (problem,), _ = provenance.check_loaded(law_conn, ledger)
    assert str(ref) in problem and "no such finished version" in problem
    # The missing step does not stop the rest of the chain being pinned again.
    text = provenance.ref_of(ledger, version_row(law_conn)["ledger_ref"])
    ledger.release(text.id, text.version, kind="pin", holder=h)
    (problem,), repinned = provenance.check_loaded(law_conn, ledger, repin=True)
    assert str(ref) in problem and repinned == [f"DAM@2024-12-01: {text}"]
    with pytest.raises(provenance.LedgerError, match="no such finished version"):
        provenance.pin(ledger, text, h, "carol")
