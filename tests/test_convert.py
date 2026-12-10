"""Conversion of Word and PDF originals to the text a splitter reads."""

from collections.abc import Sequence

import pytest

from citata.convert import ConversionError, _gutter, _Line, convert, fix_chars, paragraphs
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
        convert(tmp_path / "law.html")


@pytest.mark.parametrize("name,data", [("a.pdf", b"not a pdf"), ("a.docx", b"not a docx")])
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
