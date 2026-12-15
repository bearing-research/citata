"""The command line, run in-process with Typer's CliRunner against a fresh database."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from citata import objstore
from citata.cli import app, split_groups
from citata.db import connect

runner = CliRunner()


@pytest.fixture
def dsn(make_db, monkeypatch):
    dsn = make_db()
    monkeypatch.setenv("CITATA_DSN", dsn)
    return dsn


def run(*args: str | Path, code: int = 0):
    r = runner.invoke(app, [str(a) for a in args])
    assert r.exit_code == code, r.output
    return r


def test_help_lists_commands():
    out = run("--help").output
    for cmd in (
        "init",
        "corpus",
        "check",
        "convert",
        "load",
        "confirm",
        "end",
        "relate",
        "synonym",
        "synonyms",
        "names",
        "reindex",
        "mcp",
        "serve",
    ):
        assert cmd in out
    assert "add" in run("corpus", "--help").output


def test_check_passes_and_fails(texts):
    r = run("check", texts / "law_v1.txt", "--profile", "legal_zh", "--show")
    assert "passed every check" in r.output
    assert "第一条" in r.output
    r = run("check", texts / "law_broken.txt", "--profile", "legal_zh", code=1)
    assert "problems" in r.output


def test_unknown_profile_is_refused(texts):
    r = run("check", texts / "law_v1.txt", "--profile", "nope", code=2)
    assert "unknown splitter profile" in r.output


def test_check_missing_file_is_a_usage_error(texts):
    run("check", texts / "no_such_file.txt", "--profile", "legal_zh", code=2)


def test_workflow(dsn, texts, tmp_path):
    run("init")
    run("corpus", "add", "law", "--title", "Test regulations", "--language", "zh", code=2)  # missing options
    run("corpus", "add", "law", "--title", "Test regulations", "--language", "zh", "--tokenizer", "cjk_bigram", code=2)
    run(
        "corpus",
        "add",
        "law",
        "--title",
        "Test regulations",
        "--language",
        "zh",
        "--tokenizer",
        "cjk_bigram",
        "--profile",
        "legal_zh",
    )
    run(
        "corpus",
        "add",
        "paper",
        "--title",
        "Test papers",
        "--language",
        "en",
        "--tokenizer",
        "pg:english",
        "--profile",
        "headings",
        "--no-confirmation",
        "--no-effective-dates",
    )
    r = run(
        "load",
        texts / "law_v1.txt",
        "--corpus",
        "law",
        "--work",
        "DAM",
        "--title",
        "示例档案管理办法",
        "--version-date",
        "2024-12-01",
        "--effective-from",
        "2025-01-01",
        "--issuer",
        "测试机关",
    )
    assert json.loads(r.output)["provisions"] > 0
    run("confirm", "DAM", "2024-12-01", "--by", "librarian")
    run(
        "load",
        texts / "paper.md",
        "--corpus",
        "paper",
        "--work",
        "OB2025",
        "--title",
        "A paper",
        "--version-date",
        "2025-01-01",
    )
    run("relate", "cites", "OB2025", "DAM")
    run("synonym", "law", "电子档案", "数字档案", "--by", "librarian")
    syn = tmp_path / "synonyms.tsv"
    syn.write_text(
        "\ufeff数字档案\t电子档案\t# already there, BOM and all\n# comment\n\n移交\t交接\t转交\n", encoding="utf-8"
    )
    assert "3 pairs added" in run("synonyms", "law", syn, "--by", "librarian").output
    assert "0 pairs added" in run("synonyms", "law", syn, "--by", "librarian").output
    names = tmp_path / "names.tsv"
    names.write_text("work\tpath\tname\tsource\nDAM\t第四条\t档案移交时限条款\t测试用名称表\n", encoding="utf-8")
    assert "1 names added" in run("names", names, "--by", "librarian").output
    assert "0 names added" in run("names", names, "--by", "librarian").output
    assert "provisions indexed" in run("reindex", "--corpus", "law").output
    run("end", "DAM", "2024-12-01", "--on", "2027-01-01", "--reason", "repealed")
    assert "store matches the database" in run("verify").output

    with connect(dsn) as conn:
        corpora = conn.execute(
            "SELECT corpus_key, needs_confirmation, has_effective_dates FROM kb.corpus ORDER BY 1"
        ).fetchall()
        assert [(c["corpus_key"], c["needs_confirmation"], c["has_effective_dates"]) for c in corpora] == [
            ("law", True, True),
            ("paper", False, False),
        ]
        v = conn.execute("SELECT confirmed_by, effective_to FROM kb.version WHERE version_date = '2024-12-01'")
        row = v.fetchone()
        assert row is not None
        assert row["confirmed_by"] == "librarian"
        assert str(row["effective_to"]) == "2027-01-01"


def test_refusals_exit_2(dsn, texts, tmp_path):
    run("init")
    r = run("init", code=2)  # the schema is there already
    assert "refused by the database" in r.output and "Traceback" not in r.output
    law = ("--language", "zh", "--tokenizer", "cjk_bigram", "--profile", "legal_zh")
    run("corpus", "add", "two", "--title", "T", *law, "--read-rule", "legal,staff", code=2)  # one group only
    run(
        "corpus",
        "add",
        "law",
        "--title",
        "T",
        "--language",
        "zh",
        "--tokenizer",
        "cjk_bigram",
        "--profile",
        "legal_zh",
    )
    base = ("--corpus", "law", "--work", "DAM", "--title", "T", "--version-date", "2024-12-01")
    r = run("load", texts / "law_broken.txt", *base, code=2)
    assert "refused" in r.output
    run("confirm", "DAM", "2024-12-01", "--by", "librarian", code=2)  # no such version
    run("load", texts / "law_v1.txt", *base)
    r = run("load", texts / "law_v1.txt", *base, code=2)  # the same version twice: a unique constraint
    assert "refused by the database" in r.output and "Traceback" not in r.output
    run("confirm", "DAM", "2024-12-01", "--by", "librarian", code=2)  # no effective date: the schema's trigger
    run("relate", "cites", "DAM@2024-13-01#第一条", "DAM", code=2)
    run("relate", "cites", "DAM@2024-12-01#第1条", "DAM")  # any form the citation parser reads
    run("relate", "cites", "DAM@2024-12-01#第一条第九款", "DAM", code=2)  # a pinpoint is not a provision
    run(
        "corpus",
        "add",
        "y",
        "--title",
        "T",
        "--language",
        "zh",
        "--tokenizer",
        "cjk_bigram",
        "--profile",
        "nope",
        code=2,
    )
    run("check", texts / "law_v1.txt", "--profile", "nope", code=2)
    bad = tmp_path / "synonyms.tsv"
    bad.write_text("移交\t交接\n只有一个\n", encoding="utf-8")
    r = run("synonyms", "law", bad, "--by", "librarian", code=2)
    assert "line 2" in r.output and "Traceback" not in r.output
    bad.write_bytes("移交\t交接\n".encode("gb18030"))
    r = run("synonyms", "law", bad, "--by", "librarian", code=2)
    assert "not UTF-8" in r.output and "Traceback" not in r.output
    bad.write_text("DAM\t第九十九条\t无此条\t测试\nNOPE\t第一条\t无此法\t测试\nDAM\t第一条\n", encoding="utf-8")
    r = run("names", bad, "--by", "librarian", code=2)
    assert "line 3" in r.output and "Traceback" not in r.output
    bad.write_text("DAM\t第九十九条\t无此条\t测试\nNOPE\t第一条\t无此法\t测试\n", encoding="utf-8")
    r = run("names", bad, "--by", "librarian", code=2)
    assert "no provision '第九十九条'" in r.output and "no work 'NOPE'" in r.output
    run(
        "corpus", "add", "x", "--title", "T", "--language", "zh", "--tokenizer", "nope", "--profile", "legal_zh", code=2
    )


@pytest.mark.parametrize(
    "args",
    [
        ("confirm", "DAM", "1 Dec 2024", "--by", "librarian"),
        ("end", "DAM", "2024-12-01", "--on", "2027-01-01", "--reason", "expired"),
        ("relate", "replaces", "A", "B"),
        ("mcp", "--person", "dev"),
    ],
)
def test_bad_arguments_exit_2(args):
    run(*args, code=2)


def test_mcp_groups_are_trimmed():
    assert split_groups("staff, legal,") == ("staff", "legal")


def test_verify_reports_a_missing_file(dsn, texts, store):
    run("init")
    run(
        "corpus", "add", "law", "--title", "T", "--language", "zh", "--tokenizer", "cjk_bigram", "--profile", "legal_zh"
    )
    base = ("--corpus", "law", "--work", "DAM", "--title", "T", "--version-date", "2024-12-01")
    run("load", texts / "law_v1.txt", *base)
    orphan = objstore.put(b"orphan")
    r = run("verify", "--remove-orphans", "--grace-minutes", "0")
    assert f"orphan: {orphan} (removed)" in r.output
    for _, path in objstore.objects():
        path.unlink()
    r = run("verify", code=1)
    assert "missing:" in r.output and "(DAM@2024-12-01)" in r.output


def test_a_damaged_stored_copy_refuses_the_load(dsn, texts, store):
    run("init")
    run(
        "corpus", "add", "law", "--title", "T", "--language", "zh", "--tokenizer", "cjk_bigram", "--profile", "legal_zh"
    )
    h = objstore.put((texts / "law_v1.txt").read_bytes())
    p = objstore.path_of(h)
    p.chmod(0o644)
    p.write_bytes(b"damaged")
    base = ("--corpus", "law", "--work", "DAM", "--title", "T", "--version-date", "2024-12-01")
    r = run("load", texts / "law_v1.txt", *base, code=2)
    assert "refused by the object store" in r.output and "Traceback" not in r.output


def test_convert_writes_text_and_never_overwrites(tmp_path):
    docx = pytest.importorskip("docx")
    d = docx.Document()
    d.add_paragraph("第一条　甲。")
    d.add_paragraph("第二条　乙。")
    d.save(str(tmp_path / "law.docx"))
    run("convert", tmp_path / "law.docx")
    assert (tmp_path / "law.txt").read_text() == "第一条　甲。\n第二条　乙。\n"
    run("convert", tmp_path / "law.docx", code=2)  # law.txt exists
    run("check", tmp_path / "law.txt", "--profile", "legal_zh")
    (tmp_path / "broken.pdf").write_bytes(b"not a pdf")
    r = run("convert", tmp_path / "broken.pdf", code=2)
    assert "not a readable PDF" in r.output
    (tmp_path / "law.rtf").write_text("x")
    run("convert", tmp_path / "law.rtf", "-o", tmp_path / "rtf.txt", code=2)


def test_convert_writes_nothing_for_a_file_without_text(tmp_path, monkeypatch):
    from citata import convert as conversion

    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")
    warning = "page 1 has no text layer (a scan?): it needs OCR, and is left out"
    monkeypatch.setattr(
        conversion, "convert", lambda path, root=None, headings=False: conversion.Conversion("", [warning])
    )
    r = run("convert", scan, code=2)
    assert "no text layer" in r.output and "nothing written" in r.output
    assert not (tmp_path / "scan.txt").exists()  # so the next try, after OCR, is not refused


def test_convert_html_with_a_root(tmp_path):
    page = tmp_path / "rule.html"
    page.write_text("<html><body><p>Menu</p><div id='text'><p>51-99-001</p><p>Authority.</p></div></body></html>")
    run("convert", page, "--root", "text")
    assert (tmp_path / "rule.txt").read_text() == "51-99-001\nAuthority.\n"
    r = run("convert", page, "--root", "nowhere", "-o", tmp_path / "other.txt", code=2)
    assert "no element with id 'nowhere'" in r.output and not (tmp_path / "other.txt").exists()


def test_convert_html_with_headings(tmp_path):
    page = tmp_path / "paper.html"
    page.write_text("<html><body><h1>A paper</h1><h2>Data</h2><p>Text.</p><h3>Sample</h3><p>More.</p></body></html>")
    run("convert", page, "--headings")
    assert (tmp_path / "paper.md").read_text() == "A paper\n# Data\nText.\n## Sample\nMore.\n"
    (tmp_path / "law.docx").write_bytes(b"not read")
    r = run("convert", tmp_path / "law.docx", "--headings", code=2)
    assert "HTML and PDF files only" in r.output and not (tmp_path / "law.md").exists()


def test_fetch_load_trace_and_verify_the_ledger(ledger, web_files, texts, tmp_path, monkeypatch):
    """The ingestion trail end to end: a fetched original, a corrected text loaded from it, and its trace."""
    monkeypatch.chdir(tmp_path)
    original = (texts / "law_v1.txt").read_bytes()
    url = web_files.put("law.txt", original)
    out = json.loads(run("fetch", url, "--by", "fetcher").output)
    assert out["file"] == "law.txt" and Path("law.txt").read_bytes() == original
    run("fetch", url, code=0)  # the same bytes again: the file is left as it is
    Path("law.txt").write_text("other")
    assert "exists with other content" in run("fetch", url, code=2).output
    fixed = tmp_path / "fixed.txt"
    fixed.write_text(original.decode().replace("制定本办法", "制定本规定"), encoding="utf-8")
    run(
        "corpus",
        "add",
        "law",
        "--title",
        "Test",
        "--language",
        "zh",
        "--tokenizer",
        "cjk_bigram",
        "--profile",
        "legal_zh",
    )
    run(
        "load", fixed, "--corpus", "law", "--work", "DAM", "--title", "示例档案管理办法", "--version-date", "2024-12-01",
        "--from", out["ledger"], "--note", "typo", "--by", "editor",
    )  # fmt: skip
    r = run("trace", "DAM@2024-12-01", "--diff")
    head, _, diff = r.output.partition("\n# edit ")
    t = json.loads(head)
    assert t["loaded_by"] == "editor" and t["origin"] == {"kind": "fetched", "edited_by_hand": True, "urls": [url]}
    assert t["trace"]["step"] == "edit" and t["trace"]["inputs"][0]["step"] == "fetch"
    assert "by editor" in diff and "+第一条　为了规范示例档案的管理，保障档案真实、完整，制定本规定。" in diff
    assert "ledger matches the database" in run("verify", "--ledger").output
    assert "neither a ledger record" in run(
        "load", fixed, "--corpus", "law", "--work", "DAM", "--title", "t", "--version-date", "2025-01-01",
        "--from", "nowhere.txt", code=2,
    ).output  # fmt: skip


def test_fetch_without_a_ledger_is_refused(dsn, monkeypatch):
    monkeypatch.delenv("CITATA_LEDGER", raising=False)
    assert "CITATA_LEDGER" in run("fetch", "http://127.0.0.1:9/x", code=2).output


def test_init_makes_the_ledger_and_its_guards(dsn, tmp_path, monkeypatch):
    monkeypatch.setenv("CITATA_LEDGER", str(tmp_path / "ledger"))
    run("init")
    with connect(dsn) as c:
        row = c.execute(
            """SELECT count(*) AS n FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid
                JOIN pg_namespace s ON s.oid = r.relnamespace WHERE s.nspname = 'ledger' AND NOT t.tgisinternal"""
        ).fetchone()
    assert row is not None and row["n"] > 0


def test_trace_refuses_what_is_neither_version_nor_record(ledger):
    assert "neither a version" in run("trace", "DAM", code=2).output


def test_serve_beyond_this_machine_needs_the_proxy_secret(monkeypatch):
    monkeypatch.delenv("CITATA_PROXY_SECRET", raising=False)
    r = runner.invoke(app, ["serve", "--host", "0.0.0.0"])
    assert r.exit_code == 2 and "CITATA_PROXY_SECRET" in r.output
