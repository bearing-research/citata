"""Conversion of Word and PDF originals to the text a splitter reads."""

import importlib
import re
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from citata.convert import (
    HYPHEN_JOIN,
    ConversionError,
    _dehyphenate,
    _follows,
    _gutter,
    _Line,
    _regions,
    convert,
    fix_chars,
    paragraphs,
)
from citata.split import split

docx = pytest.importorskip("docx")


def test_fix_chars_replaces_radicals_only():
    # U+2F00 KANGXI RADICAL ONE looks like 一; U+F900, a compatibility ideograph, like U+8C48.
    assert fix_chars("第\u2f00条　（甲）\uf900") == "第一条　（甲）\u8c48"


def test_docx_paragraphs_tables_and_numbering(tmp_path):
    d = docx.Document()
    d.add_paragraph("中华人民共和国测试法")
    d.add_paragraph("第一条　为了测试，制定本法。")
    d.add_paragraph("第二条　税率如下：")
    t = d.add_table(rows=2, cols=3)
    for r, row in enumerate([("级数", "所得额", "税率"), ("1", "不超过36000元的", "3")]):
        for c, v in enumerate(row):
            t.cell(r, c).text = v
    d.add_paragraph("第三条　本法自公布之日起施行。", style="List Number")  # automatic numbering
    path = tmp_path / "law.docx"
    d.save(str(path))
    c = convert(path)
    assert c.text == (
        "中华人民共和国测试法\n第一条　为了测试，制定本法。\n第二条　税率如下：\n"
        "级数\t所得额\t税率\n1\t不超过36000元的\t3\n第三条　本法自公布之日起施行。\n"
    )
    assert len(c.warnings) == 1 and "automatic numbering" in c.warnings[0]
    assert split(c.text, "legal_zh").ok


def test_unknown_format(tmp_path):
    with pytest.raises(ConversionError):
        convert(tmp_path / "law.rtf")


@pytest.mark.parametrize("name,data", [("a.pdf", b"not a pdf"), ("a.docx", b"not a docx"), ("a.html", b"")])
def test_damaged_files_raise_conversion_error(tmp_path, name, data):
    (tmp_path / name).write_bytes(data)
    with pytest.raises(ConversionError):
        convert(tmp_path / name)


def test_zip_that_is_not_a_word_file(tmp_path):
    import zipfile

    with zipfile.ZipFile(tmp_path / "a.docx", "w") as z:
        z.writestr("x.txt", "hi")
    with pytest.raises(ConversionError):
        convert(tmp_path / "a.docx")


def _page(page: int, rows: Sequence[tuple[float, float, str]], top: float = 80.0) -> list[_Line]:
    """Lines of one A4 page, 28pt apart, from (x0, x1, text)."""
    return [_Line(page, x0, x1, top + 28 * i, top + 28 * i + 14, text) for i, (x0, x1, text) in enumerate(rows)]


def test_pdf_paragraphs_rebuilt_from_layout():
    # Left margin 90, right 505, 14pt characters; paragraphs indented two characters (118); titles centred.
    p1 = [
        *_page(1, [(250, 345, "测试准则"), (240, 355, "第一章 总 则")]),
        *_page(
            1,
            [
                (118, 505, "第一条 为了规范测试工作，明确测试人员的责任，"),
                (90, 300, "制定本准则。"),
                (118, 505, "第二条 本准则适用于测试人员执行的全部"),
                (90, 505, "测试工作，包括按照 ISO"),
            ],
            top=170,
        ),
        _Line(1, 20, 200, 40, 50, "测试协会文件"),  # running header
        _Line(1, 295, 300, 783, 797, "1"),  # page number
    ]
    p2 = [
        *_page(2, [(90, 300, "9001 执行的测试。"), (118, 400, "当测试人员认为必要时，可以咨询专家。")]),
        _Line(2, 20, 200, 40, 50, "测试协会文件"),
        _Line(2, 290, 305, 783, 797, "- 2 -"),
    ]
    p3 = [*_page(3, [(118, 300, "第三条 本准则自公布之日起施行。")]), _Line(3, 20, 200, 40, 50, "测试协会文件")]
    text = paragraphs(p1 + p2 + p3, em=14, page_width=595, page_height=842)
    assert text == (
        "测试准则\n第一章 总 则\n"
        "第一条 为了规范测试工作，明确测试人员的责任，制定本准则。\n"
        "第二条 本准则适用于测试人员执行的全部测试工作，包括按照 ISO 9001 执行的测试。\n"
        "当测试人员认为必要时，可以咨询专家。\n"
        "第三条 本准则自公布之日起施行。\n"
    )
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["第一条", "第二条", "第三条"]


def test_pdf_contents_entries_that_reach_the_margin_stay_apart():
    # as in a rulebook whose sections are indented and whose next chapter starts at the margin
    rows = [
        (90, 505, "第一章 总 则 .......... 5"),
        (118, 505, "第一节 基本原则 .......... 6"),
        (90, 505, "第二章 信息披露……………… 12"),
        (90, 505, "第三章 附 则 .......... 23"),
    ]
    text = paragraphs(_page(1, rows), em=14, page_width=595, page_height=842)
    assert text.splitlines() == [t for _, _, t in rows]


def test_pdf_short_document_of_single_line_paragraphs():
    # Most lines indented: the left margin is still the outer edge that several lines share, not the commonest one.
    rows = [(118, 400, f"第{n}条 短条文。") for n in "一二三四五六"]
    rows[1:1] = [(118, 505, "第七条 这一条比较长，需要换行才能写完它的"), (90, 200, "全部内容。")]
    rows += [(118, 505, "第八条 这一条也比较长，同样需要换行才能写完"), (90, 200, "全部内容。")]
    text = paragraphs(_page(1, rows), em=14, page_width=595, page_height=842)
    assert "第七条 这一条比较长，需要换行才能写完它的全部内容。\n" in text
    assert "第八条 这一条也比较长，同样需要换行才能写完全部内容。\n" in text


def _chars(x0: float, x1: float, top: float, n: int, size: float = 10) -> list[dict]:
    return [
        {"x0": x0 + i * size, "x1": x0 + (i + 1) * size, "top": top, "bottom": top + size, "text": "字", "size": size}
        for i in range(n)
        if x0 + (i + 1) * size <= x1
    ]


def test_gutter_found_only_between_two_columns():
    # A gazette page 480pt wide: columns 10..230 and 250..470, 30 lines each.
    two = [c for y in range(30) for c in _chars(10, 230, 40 + 20 * y, 22) + _chars(250, 470, 40 + 20 * y, 22)]
    g = _gutter(two, 480, 10)
    assert g is not None and 230 <= g <= 250
    one = [c for y in range(30) for c in _chars(10, 470, 40 + 20 * y, 46)]
    assert _gutter(one, 480, 10) is None
    # A title across the gutter does not hide it.
    assert _gutter(two + _chars(150, 330, 10, 18), 480, 10) is not None


def test_pdf_columns_read_left_then_right():
    left = [
        _Line(1, 31, 229, 78, 88, "第一条 为了加强测试监督，", block=0, column="L"),
        _Line(1, 10, 229, 98, 108, "制定本法。这一行写满了左栏的全部宽度呀", block=0, column="L"),
        _Line(1, 10, 120, 118, 128, "直到这里。", block=0, column="L"),
        _Line(1, 31, 229, 138, 148, "第二条 测试机关依法独立行使测试监督", block=0, column="L"),
    ]
    right = [
        _Line(1, 251, 470, 78, 88, "权，不受其他行政机关的干涉。这一行也很长", block=1, column="R"),
        _Line(1, 251, 330, 98, 108, "到这里结束。", block=1, column="R"),
        _Line(1, 272, 470, 118, 128, "第三条 本法自公布之日起施行。", block=1, column="R"),
    ]
    text = paragraphs(right + left, em=10, page_width=480, page_height=842)
    assert text.splitlines() == [
        "第一条 为了加强测试监督，制定本法。这一行写满了左栏的全部宽度呀直到这里。",
        "第二条 测试机关依法独立行使测试监督权，不受其他行政机关的干涉。这一行也很长到这里结束。",
        "第三条 本法自公布之日起施行。",
    ]


def test_docx_table_cells_content_controls_and_radicals(tmp_path):
    from docx.oxml.ns import qn
    from docx.oxml.parser import OxmlElement

    d = docx.Document()
    t = d.add_table(rows=2, cols=4)
    for c, v in enumerate(("级数", "税率", "税率", "备注")):
        t.cell(0, c).text = v
    t.cell(0, 1).merge(t.cell(0, 2))  # one merged cell: written once
    for c, v in enumerate(("1", "3%", "3%", "")):
        t.cell(1, c).text = v  # equal values and an empty cell: all kept
    # A paragraph inside a content control (w:sdt), and a radical with no compatibility mapping (U+2ED3).
    sdt, content = OxmlElement("w:sdt"), OxmlElement("w:sdtContent")
    p = d.add_paragraph("第一条　⻓江。")
    content.append(p._p)
    sdt.append(content)
    d.element.body.insert(len(d.element.body) - 1, sdt)
    assert d.element.body[-1].tag == qn("w:sectPr")
    path = tmp_path / "t.docx"
    d.save(str(path))
    c = convert(path)
    assert c.text.splitlines() == ["级数\t税率 税率\t备注", "1\t3%\t3%\t", "第一条　⻓江。"]
    assert any("⻓" in w for w in c.warnings)


def test_pdf_page_furniture_judged_by_each_page_size():
    # A portrait page (842pt) and a shorter landscape one (595pt): "12" near the portrait page's foot is body text.
    lines = [
        *_page(1, [(118, 505, "第一条 本法所称标准，"), (90, 300, "如下："), (118, 140, "12")], top=620),
        _Line(1, 295, 300, 800, 812, "1", page_height=842),
        _Line(2, 118, 400, 100, 114, "第二条 本法自公布之日起施行。", page_height=595),
        _Line(2, 295, 300, 560, 572, "2", page_height=595),
    ]
    for ln in lines:
        ln.page_height = ln.page_height or (842 if ln.page == 1 else 595)
    text = paragraphs(lines, em=14, page_width=842, page_height=595)
    assert text.splitlines() == ["第一条 本法所称标准，如下：", "12", "第二条 本法自公布之日起施行。"]


def _words(x0: float, x1: float, top: float, seed: int, size: float = 10) -> list[dict]:
    """A line of Latin words from x0 to x1: letters half an em wide, a gap (no character) after each word."""
    out, x, n = [], x0, seed
    while x + size / 2 <= x1:
        n = (n * 7 + 3) % 11  # word lengths 2..8, different on each line
        for _ in range(2 + n % 7):
            if x + size / 2 <= x1:
                out.append({"x0": x, "x1": x + size / 2, "top": top, "bottom": top + size, "text": "a", "size": size})
                x += size / 2
        x += size / 4
    return out


def test_no_gutter_in_a_single_column():
    # Latin text: more than fifty letters to the line, so no x is crossed by many of the page's characters.
    latin = [c for y in range(24) for c in _words(72, 523, 72 + 14 * y, y)]
    assert len(latin) > 1500 and _gutter(latin, 595, 10) is None
    # Chinese text in which two lines in three are short: the short lines have nothing on the far side.
    short = [c for y in range(30) for c in _chars(10, 470, 40 + 20 * y, 46 if y % 3 == 0 else 20)]
    assert _gutter(short, 480, 10) is None


def test_gutter_found_under_a_passage_set_across_both_columns():
    # A first page: ten lines across the page (an order, the title, its note), then two columns of fourteen.
    across = [c for y in range(10) for c in _chars(10, 470, 40 + 20 * y, 46)]
    contents = [c for y in range(6) for c in _chars(30, 230, 240 + 20 * y, 8)]  # a table of contents: short lines
    left = [c for y in range(8) for c in _chars(10, 230, 360 + 20 * y, 22)]
    right = [c for y in range(14) for c in _chars(250, 470, 240 + 20 * y, 22)]
    g = _gutter(across + contents + left + right, 480, 10)
    assert g is not None and 230 <= g <= 250


@pytest.mark.parametrize("start", [150, 155])  # the gutter (240) between two of the title's characters, or in one
def test_a_title_across_the_gutter_is_a_band_of_its_own(start):
    two = [c for y in range(30) for c in _chars(10, 230, 60 + 20 * y, 22) + _chars(250, 470, 60 + 20 * y, 22)]
    page = SimpleNamespace(chars=two + _chars(start, start + 180, 30, 18))
    regions = _regions(page, 480, 700, 10)
    assert [r[1] for r in regions] == ["L", "R", "", "L", "R"]
    block, _, x0, top, x1, bottom = regions[2]
    assert (x0, x1) == (0.0, 481) and top < 30 and 40 < bottom < 60


def test_pdf_odd_and_even_pages_with_different_margins():
    # A bound book: even pages are set 20pt further right. Three-line paragraphs on every page.
    def page(n: int, shift: float) -> list[_Line]:
        rows = []
        for i in range(4):
            rows += [
                (118 + shift, 505 + shift, f"第{n}页第{i}段，这一段比较长，"),
                (90 + shift, 505 + shift, "需要三行才能写完，"),
                (90 + shift, 300 + shift, "到此为止。"),
            ]
        return [_Line(n, x0, x1, 100 + 20 * i, 110 + 20 * i, text) for i, (x0, x1, text) in enumerate(rows)]

    lines = [ln for n in (1, 2, 3, 4) for ln in page(n, 20 if n % 2 == 0 else 0)]
    text = paragraphs(lines, em=14, page_width=595, page_height=842)
    assert len(text.splitlines()) == 16
    assert text.splitlines()[4] == "第2页第0段，这一段比较长，需要三行才能写完，到此为止。"


def test_pdf_a_number_ending_the_text_of_a_page_is_not_its_page_number():
    def page(n: int, last: str, number: str | None) -> list[_Line]:
        rows = [(118, 505, f"第{n}条 下列金额由本条规定，"), (90, 300, "分别为："), (118, 150, last)]
        out = [_Line(n, x0, x1, 716 + 20 * i, 726 + 20 * i, text) for i, (x0, x1, text) in enumerate(rows)]
        if number:  # printed as close under the text as the text's own lines are
            out.append(_Line(n, 295, 300, 776, 786, number))
        return out

    # Pages 1 to 3 carry their numbers; page 4 has none, and its text ends in "100" (as page 2's does).
    lines = page(1, "一百元。", "1") + page(2, "100", "2") + page(3, "三百元。", "3") + page(4, "100", None)
    text = paragraphs(lines, em=10, page_width=595, page_height=842).splitlines()
    assert [t for t in text if t.isdigit()] == ["100", "100"]
    assert len(text) == 8  # no page number is left among them


def test_docx_text_inside_inline_wrappers_and_nested_tables(tmp_path):
    from docx.oxml.ns import qn
    from docx.oxml.parser import OxmlElement

    def wrap(paragraph, tag: str, text: str, text_tag: str = "w:t") -> None:
        """Append <tag><w:r><w:t>text</w:t></w:r></tag> to the paragraph."""
        outer, r, t = OxmlElement(tag), OxmlElement("w:r"), OxmlElement(text_tag)
        t.text = text
        r.append(t)
        outer.append(r)
        paragraph._p.append(outer)

    d = docx.Document()
    p = d.add_paragraph("第一条　本法自")
    wrap(p, "w:smartTag", "2020年")  # a date marked as a smart tag
    wrap(p, "w:ins", "5月")  # a tracked insertion: in the text
    wrap(p, "w:del", "6月", "w:delText")  # a tracked deletion: not in the text
    wrap(p, "w:fldSimple", "28日")  # a field's result
    p.add_run("起施行。")
    # lxml ships no type information that ty reads, so its module is loaded by name.
    d.element.body.insert(0, importlib.import_module("lxml.etree").Comment("a comment in the body"))
    outer = d.add_table(rows=1, cols=2)
    outer.cell(0, 0).text = "甲"
    inner = outer.cell(0, 1).add_table(rows=1, cols=2)
    inner.cell(0, 0).text = "乙"
    inner.cell(0, 1).text = "丙"
    assert d.element.body[-1].tag == qn("w:sectPr")
    path = tmp_path / "w.docx"
    d.save(str(path))
    c = convert(path)
    assert c.text.splitlines() == ["第一条　本法自2020年5月28日起施行。", "甲\t乙 丙"]
    assert c.warnings == []


def test_html_blocks_tables_and_furniture(tmp_path):
    page = tmp_path / "chapter.html"
    page.write_bytes(
        b"<!DOCTYPE html><html><head><meta charset='windows-1252'><title>Not text</title>"
        b"<style>p {color: red}</style></head><body><nav>Home | Laws</nav>"
        b"<header>Site name</header><main><h1>Chapter 9.04</h1>"
        b"<p>9.04.010\xa0 Purpose.\n  This   chapter <b>regulates</b> sheds\x97and fences.</p>"
        b"<div>A.<br>B. <a class='btn btn-outline' href='x.pdf'>PDF</a>Second line.</div>"
        b"<table><tr><th>Use</th><th>Load</th></tr><tr><td><p>Roof</p><p>snow</p></td><td>25</td></tr>"
        b"<tr><td></td><td></td></tr></table>"
        b"<p style='display: none'>Hidden.</p><p hidden>Also hidden.</p><button>Print</button>"
        b"<img src='a.png' alt='Figure 1'><!-- a comment -->Tail text.</main>"
        b"<footer>Contact us</footer><script>var x = 1;</script></body></html>"
    )
    c = convert(page)
    assert c.text == (
        "Chapter 9.04\n9.04.010 Purpose. This chapter regulates sheds—and fences.\nA.\nB. Second line.\n"
        "Use\tLoad\nRoof snow\t25\nTail text.\n"
    )
    assert c.warnings == ["content that is not text was left out: img"]


def test_html_root_and_encoding(tmp_path):
    page = tmp_path / "rule.htm"
    page.write_bytes(
        "<html><body><div id='menu'>Menu</div><div id='text'><h3>51-99-001</h3><p>Café § 3.</p></div>"
        "<section><p>Other</p></section></body></html>".encode()
    )
    assert convert(page).text == "Menu\n51-99-001\nCafé § 3.\nOther\n"  # UTF-8 without a <meta charset>
    assert convert(page, "text").text == "51-99-001\nCafé § 3.\n"
    assert convert(page, "section").text == "Other\n"
    with pytest.raises(ConversionError, match="no element with id 'nowhere'"):
        convert(page, "nowhere")
    with pytest.raises(ConversionError, match="HTML files only"):
        convert(tmp_path / "a.pdf", "text")


def test_html_xhtml_legacy_charsets_and_whitespace(tmp_path):
    page = tmp_path / "x.html"
    page.write_bytes(
        b'<?xml version="1.0" encoding="utf-8"?><html><body><p>build\xc2\xadings\xe2\x80\x80here</p></body></html>'
    )
    assert convert(page).text == "buildings here\n"
    # labels read as browsers read them: gb2312 as GB18030 (\u9555 is GBK only), iso-8859-1 as Windows-1252
    page.write_bytes(
        b"<html><head><meta charset='gb2312'></head><body><p>" + "朱镕基".encode("gbk") + b"</p></body></html>"
    )
    c = convert(page)
    assert (c.text, c.warnings) == ("朱镕基\n", [])
    page.write_bytes(b"<html><head><meta charset='iso-8859-1'></head><body><p>\x93x\x94</p></body></html>")
    assert convert(page).text == "\u201cx\u201d\n"
    # bytes that do not decode are replaced, with a warning
    page.write_bytes(b"<html><head><meta charset='utf-8'></head><body><p>a\xffb</p></body></html>")
    c = convert(page)
    assert c.text == "a\ufffdb\n" and any("U+FFFD" in w for w in c.warnings)


def test_html_pre_sectioning_headers_and_hidden_cells(tmp_path):
    page = tmp_path / "p.html"
    page.write_bytes(
        b"<html><body><header>Site</header><article><header><h1>Chapter 16.04</h1></header>"
        b"<pre>16.04.010 Purpose.\n16.04.020   Definitions.</pre>"
        b"<table><tr><td>Roof</td><td style='display:none'>id 42</td><td>25</td></tr></table>"
        b"<footer>Ord. 1 \xc2\xa7 1, 2020.</footer></article><footer>Contact</footer></body></html>"
    )
    assert convert(page).text == (
        "Chapter 16.04\n16.04.010 Purpose.\n16.04.020 Definitions.\nRoof\t25\nOrd. 1 \u00a7 1, 2020.\n"
    )


def test_html_headings_from_sections(tmp_path):
    """A page cut into <section> elements, as LaTeXML writes a paper: levels from the sections, the title and labels
    set inside a section's blocks stay text, formulas as TeX, a footnote after its paragraph, LaTeXML's marks and
    back-links left out, and lines that would read as Markdown escaped."""
    page = tmp_path / "paper.html"
    page.write_text(
        "<html><body><nav>Menu</nav><article class='ltx_document'><h1>Order books</h1>"
        "<div class='ltx_authors'>A. Author</div>"
        "<div class='ltx_abstract'><h6>Abstract</h6><p>We study spreads.</p></div>"
        "<section><h2><span class='ltx_tag'>1 </span>Introduction</h2>"
        "<p>Depth<span class='ltx_note'><sup class='ltx_note_mark'>1</sup><span class='ltx_note_outer'>"
        "<span class='ltx_note_content'><sup class='ltx_note_mark'>1</sup><span class='ltx_tag ltx_tag_note'>1</span>"
        "Resting volume.</span></span></span> matters at "
        "<math alttext='\\sigma_{t}' display='inline'><mi>σ</mi></math> and $5.</p>"
        "<p># of trades is a count.</p><pre>```\nx = 1\n```</pre>"
        "<section><h3>1.1 Data</h3><p>Daily data.</p>"
        "<div class='ltx_theorem'><h6 class='ltx_runin'>Theorem 1.</h6><p>Spreads are positive.</p></div>"
        "<table class='ltx_equation'><tr><td></td><td><math alttext='\\displaystyle s=a-b,'><mi>s</mi></math>"
        "</td><td></td><td>(1)</td></tr></table>"
        "<section><h5>Robustness.</h5><p>Other years.</p></section></section></section>"
        "<section><h2>References</h2><ul><li>[1] A. Author (2020) Depth. <span class='ltx_bibblock ltx_bib_cited'>"
        "Cited by: §1.</span></li></ul></section></article></body></html>"
    )
    c = convert(page, "article", headings=True)
    assert c.text.splitlines() == [
        "Order books",
        "A. Author",
        "# Abstract",
        "We study spreads.",
        "# 1 Introduction",
        "Depth matters at \\(\\sigma_{t}\\) and $5.",
        "1 Resting volume.",
        "\\# of trades is a count.",
        "\\```",
        "x = 1",
        "\\```",
        "## 1.1 Data",
        "Daily data.",
        "Theorem 1.",
        "Spreads are positive.",
        "\\[s=a-b,\\] (1)",
        "### Robustness.",
        "Other years.",
        "# References",
        "[1] A. Author (2020) Depth.",
    ]
    assert c.warnings == []
    r = split(c.text, "headings")
    assert r.ok, r.problems
    assert [s.path for s in r.provisions] == [
        "Abstract",
        "1 Introduction",
        "1 Introduction/1.1 Data",
        "1 Introduction/1.1 Data/Robustness.",
        "References",
    ]
    # without --headings the same page has no marks, and nothing is escaped
    plain = convert(page, "article").text.splitlines()
    assert "Introduction" not in plain and "1 Introduction" in plain and "# of trades is a count." in plain


def test_html_headings_by_tag(tmp_path):
    """Without sections the tags give the levels, counted among the tags the page uses; a heading's lines are
    joined; a formula without TeX keeps its characters."""
    page = tmp_path / "flat.html"
    page.write_text(
        "<html><body><h2>Methods</h2><p>Text <math><mi>x</mi><mo>+</mo><mi>y</mi></math>.</p>"
        "<h4>Sample<br>selection</h4><p>More.</p><h2>Results</h2><h1>Second top heading</h1></body></html>"
    )
    c = convert(page, headings=True)
    assert c.text == (
        "## Methods\nText x+y.\n### Sample selection\nMore.\n## Results\n# Second top heading\n"
    )  # two <h1>: neither is a title
    assert split(c.text, "headings").problems == ["heading 'Methods' jumps from level 0 to 2"]
    with pytest.raises(ConversionError, match="HTML and PDF files only"):
        convert(tmp_path / "a.docx", headings=True)


BODY = (10.0, "Times-Roman")


def _paper_line(page: int, top: float, text: str, style: tuple[float, str] = BODY, x1: float = 505) -> _Line:
    return _Line(page, 90, x1, top, top + style[0], text, size=style[0], font=style[1])


def test_pdf_headings_of_a_paper():
    """Numbered headings set apart from the text, and unnumbered ones set like the first level, are marked; a
    contents list, a numbered list in the text's own style and a formula line are not; a heading wrapped onto a
    second line is joined; a word broken at a line end is joined where the whole word occurs elsewhere."""
    big, mid = (14.0, "Times-Bold"), (12.0, "Times-Bold")
    lines = [
        _paper_line(1, 40, "Order books and spreads", (17.0, "Times-Bold"), x1=400),
        _paper_line(1, 70, "Contents", big, x1=200),
        _paper_line(1, 100, "1 Introduction . . . . . . . . 1", x1=300),
        _paper_line(1, 120, "2 Data . . . . . . . . . . . . 2", x1=300),
        _paper_line(1, 150, "Abstract", big, x1=200),
        _paper_line(1, 180, "Spreads narrow when depth rises; we measure the volatil-"),
        _paper_line(1, 195, "ity of spreads and their long-", x1=505),
        _paper_line(1, 210, "range dependence.", x1=200),
        _paper_line(1, 240, "1 Introduction", big, x1=200),
        _paper_line(1, 270, "Volatility matters.", x1=200),
        _paper_line(1, 300, "1. A numbered point in the text.", x1=300),
        _paper_line(1, 330, "2 Data and the sample of order books used in", big),
        _paper_line(1, 350, "this paper", big, x1=200),
        _paper_line(1, 380, "2.1 Sample", mid, x1=200),
        _paper_line(1, 410, "Daily data.", x1=200),
        _paper_line(1, 440, "T Σ", (12.0, "CMMI12"), x1=150),
        _paper_line(1, 470, "2.2 Filters", mid, x1=200),
        _paper_line(1, 500, "Quotes are filtered.", x1=200),
        _paper_line(1, 530, "References", big, x1=200),
        _paper_line(1, 560, "[1] A. Author. Depth. 2020.", x1=300),
    ]
    text = paragraphs(lines, em=10, page_width=595, page_height=842, headings=True)
    assert text.splitlines() == [
        "Order books and spreads",
        "# Contents",
        "1 Introduction . . . . . . . . 1",
        "2 Data . . . . . . . . . . . . 2",
        "# Abstract",
        "Spreads narrow when depth rises; we measure the volatility of spreads and their long-range dependence.",
        "# 1 Introduction",
        "Volatility matters.",
        "1. A numbered point in the text.",
        "# 2 Data and the sample of order books used in this paper",
        "## 2.1 Sample",
        "Daily data.",
        "T Σ",
        "## 2.2 Filters",
        "Quotes are filtered.",
        "# References",
        "[1] A. Author. Depth. 2020.",
    ]
    r = split(text, "headings")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions][2:5] == [
        "1 Introduction",
        "2 Data and the sample of order books used in this paper",
        "2 Data and the sample of order books used in this paper/2.1 Sample",
    ]
    # without headings nothing is marked, and the hyphens are decided the same way
    plain = paragraphs(lines, em=10, page_width=595, page_height=842).splitlines()
    assert "1 Introduction" in plain and not any(t.startswith("#") for t in plain)


def test_pdf_heading_numbers_must_follow():
    """The longest run of numbers that follow one another wins: a heading whose number was not found (4) leaves its
    first subsection (4.1) in place, and stray numbers in a heading's style that break the order are text."""
    big = (14.0, "Times-Bold")
    rows = ["1 Introduction", "2 Model", "3 Results", "4.1 Robustness", "4.2 Other years", "9 Stray", "5 Conclusion"]
    lines = [
        _paper_line(1, 10, "A line of front matter as wide as the text"),
        _paper_line(1, 25, "A second line as wide"),
        _paper_line(1, 40, "and a short one.", x1=200),
    ]
    for k, t in enumerate(rows):
        style = big if "." not in t.split()[0] else (12.0, "Times-Bold")
        lines += [_paper_line(1, 60 + 60 * k, t, style, x1=250), _paper_line(1, 90 + 60 * k, "Text.", x1=200)]
    text = paragraphs(lines, em=10, page_width=595, page_height=842, headings=True)
    assert [t for t in text.splitlines()[1:] if t != "Text."] == [
        "# 1 Introduction", "# 2 Model", "# 3 Results", "## 4.1 Robustness", "## 4.2 Other years", "9 Stray",
        "# 5 Conclusion",
    ]  # fmt: skip


def test_html_headings_review_cases(tmp_path):
    """A footnote in a table cell goes after the row; a heading in a table cell or a dropped menu is text and does
    not count for the levels; a row that would open a code fence is escaped; a formula without TeX shows only its
    presented characters; levels stop at 6."""
    page = tmp_path / "p.html"
    page.write_text(
        "<html><body><nav><h3>Menu</h3></nav><h2>A</h2><p>x</p><h4>B</h4>"
        "<table><tr><td>Cell<span class='ltx_note_outer'>Note one.</span></td><td><p>Two</p></td></tr>"
        "<tr><td><h2>Scope</h2><p>Text</p></td></tr><tr><td></td><td>```</td></tr></table>"
        "<p><math><semantics><mrow><mi>x</mi><mo>+</mo><mi>y</mi></mrow><annotation-xml encoding='MathML-Content'>"
        "<apply><plus/><ci>x</ci><ci>y</ci></apply></annotation-xml></semantics></math></p></body></html>"
    )
    c = convert(page, headings=True)
    assert c.text.splitlines() == ["# A", "x", "## B", "Cell\tTwo", "Note one.", "Scope Text", "\\\t```", "x+y"]
    assert split(c.text, "headings").ok
    deep = tmp_path / "deep.html"
    deep.write_text("<html><body>" + "".join(f"<section><h2>L{k}</h2>" for k in range(1, 9)) + "</body></html>")
    assert convert(deep, headings=True).text.splitlines()[-1] == "###### L8"


def test_pdf_roman_numbered_sections_with_lettered_subsections():
    big, small = (12.0, "Times-Bold"), (10.0, "Times-Italic")
    rows = [("I. Introduction", big), ("II. Model", big), ("A. Setup", small), ("B. Solution", small),
            ("III. Results", big), ("A. Data", small)]  # fmt: skip
    lines = [_paper_line(1, 10, "A line of front matter as wide as the text"), _paper_line(1, 25, "Second line")]
    lines.append(_paper_line(1, 40, "and a short one.", x1=200))
    for k, (t, style) in enumerate(rows):
        lines += [_paper_line(1, 60 + 60 * k, t, style, x1=250), _paper_line(1, 90 + 60 * k, "Text.", x1=200)]
    text = paragraphs(lines, em=10, page_width=595, page_height=842, headings=True)
    assert [t for t in text.splitlines()[1:] if t != "Text."] == [
        "# I. Introduction", "# II. Model", "## A. Setup", "## B. Solution", "# III. Results", "## A. Data",
    ]  # fmt: skip


def test_html_headings_second_review_cases(tmp_path):
    """A section titled by a lone first heading of the page counts no level; headings in divs beside an unrelated
    section take their tags' levels; a footnote stays with its own section; a section with no heading of its own
    adds no level; a hidden heading first in a section does not hide the next one."""
    cases = {
        "<main><section><h1>Title</h1><p>x</p><section><h2>Intro</h2><p>y</p></section></section></main>": [
            "Title", "x", "# Intro", "y",
        ],
        "<div><h2>A</h2><p>x</p><h3>B</h3><p>y</p></div><section><p>z</p></section>": ["# A", "x", "## B", "y", "z"],
        "<section><h2>A</h2><p>Text<span class='ltx_note_outer'>Note.</span> more</p>"
        "<section><h3>B</h3><p>y</p></section></section>": ["# A", "Text more", "Note.", "## B", "y"],
        "<section><h2>Intro</h2><p>x</p><section><section><h4>Deep</h4><p>y</p></section></section></section>": [
            "# Intro", "x", "## Deep", "y",
        ],
        "<section><h2 aria-hidden='true'>Hidden</h2><h2>Results</h2><p>x</p></section>": ["# Results", "x"],
    }  # fmt: skip
    for k, (body, expected) in enumerate(cases.items()):
        page = tmp_path / f"p{k}.html"
        page.write_text(f"<html><body>{body}</body></html>")
        c = convert(page, headings=True)
        assert c.text.splitlines() == expected, body
        assert split(c.text, "headings").ok


def test_pdf_heading_numbers_skip_one_level_at_most():
    assert _follows((3,), (4, 1))
    assert not _follows((3,), (4, 1, 1))
    assert _follows((3, 1), (3, 2, 1))


def test_pdf_ieee_appendix_stays_top_level():
    big, small = (12.0, "Times-Bold"), (10.0, "Times-Italic")
    rows = [("I. Introduction", big), ("II. Model", big), ("A. Setup", small), ("B. Solution", small),
            ("Appendix A Proofs", big)]  # fmt: skip
    lines = [_paper_line(1, 10, "A line of front matter as wide as the text"), _paper_line(1, 25, "Second line")]
    lines.append(_paper_line(1, 40, "and a short one.", x1=200))
    for k, (t, style) in enumerate(rows):
        lines += [_paper_line(1, 60 + 60 * k, t, style, x1=250), _paper_line(1, 90 + 60 * k, "Text.", x1=200)]
    text = paragraphs(lines, em=10, page_width=595, page_height=842, headings=True)
    assert [t for t in text.splitlines()[1:] if t != "Text."] == [
        "# I. Introduction", "# II. Model", "## A. Setup", "## B. Solution", "# Appendix A Proofs",
    ]  # fmt: skip


def test_pdf_dehyphenation_keeps_a_hyphen_the_text_uses():
    j = HYPHEN_JOIN
    assert _dehyphenate([f"we re-{j}cover the value", "and re-cover it", "then recover"])[0] == "we re-cover the value"
    assert _dehyphenate([f"volatil-{j}ity is high", "volatility"])[0] == "volatility is high"
    assert _dehyphenate([f"long-{j}range"])[0] == "long-range"


def _cjk_pdf(path: Path, runs: Sequence[tuple[float, float, str]]) -> None:
    """A one-page PDF of (x, y, text): Chinese in a CJK font, ASCII runs in Helvetica, 14pt."""
    ops = []
    for x, y, text in runs:
        shown = f"/F2 14 Tf 1 0 0 1 {x} {y} Tm ({text}) Tj" if text.isascii() else ""
        ops.append(shown or f"/F1 14 Tf 1 0 0 1 {x} {y} Tm <{text.encode('utf-16-be').hex()}> Tj")
    stream = "BT " + " ".join(ops) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R /F2 7 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H /DescendantFonts [6 0 R] >>",
        "<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light /DW 1000 "
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 2 >> >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = "%PDF-1.4\n", []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n"
    table = "".join(f"{at:010d} 00000 n \n" for at in offsets)
    size = len(objects) + 1
    path.write_bytes(
        f"{out}xref\n0 {size}\n0000000000 65535 f \n{table}trailer\n<< /Size {size} /Root 1 0 R >>\n"
        f"startxref\n{len(out)}\n%%EOF\n".encode("ascii")
    )


def test_pdf_digits_set_lower_than_the_chinese_stay_in_their_line(tmp_path):
    # as in a regulator's PDF whose digits, in a Latin font, sit about a third of a character below the Chinese
    _cjk_pdf(
        tmp_path / "a.pdf",
        [
            (118, 700, "第一条 累计质押比例达到"),
            (286, 698.4, "80%"),
            (314, 700, "以上的，应当披露质押用途。"),
        ],
    )
    text = convert(tmp_path / "a.pdf").text
    assert re.sub(r"[ \t]", "", text) == "第一条累计质押比例达到80%以上的，应当披露质押用途。\n"
