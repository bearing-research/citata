import pytest

from citata.numerals import cn2int, int2cn
from citata.split import get_profile, split


@pytest.fixture
def read(texts):
    """Read one of the test texts by name."""
    return lambda name: (texts / name).read_text()


@pytest.mark.parametrize(
    "n,s",
    [
        (1, "一"),
        (10, "十"),
        (11, "十一"),
        (20, "二十"),
        (105, "一百零五"),
        (110, "一百一十"),
        (1001, "一千零一"),
        (1260, "一千二百六十"),
        (10010, "一万零一十"),
    ],
)
def test_numerals_round_trip(n, s):
    assert int2cn(n) == s
    assert cn2int(s) == n


def test_numeral_variants():
    assert cn2int("两百") == 200
    assert cn2int("〇") == 0
    with pytest.raises(ValueError):
        cn2int("十x")


def test_legal_profile_passes_and_rejoins(read):
    text = read("law_v1.txt")
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == [
        "第一条",
        "第二条",
        "第三条",
        "第四条",
        "第五条",
        "第六条",
        "第六条之一",
        "第七条",
    ]
    assert "".join(s.raw for s in r.segments) == text
    p4 = r.provisions[3]
    assert p4.heading_path == "第二章 档案的收集 / 第一节 一般规定"
    assert r.provisions[0].heading_path == "第一章 总则"  # spaces between the characters of a title are dropped


def test_legal_profile_without_toc(read):
    assert split(read("law_v2.txt"), "legal_zh").ok


def test_legal_profile_reports_gaps_repeats_and_toc(read):
    r = split(read("law_broken.txt"), "legal_zh")
    joined = "\n".join(r.problems)
    assert "expected 2" in joined
    assert "occurs twice" in joined
    assert "table of contents" in joined


def test_legal_profile_reports_text_under_a_heading():
    text = (
        "目录\n第一章　总则\n第二章　附则\n\n第一章　总则\n第一条　甲。\n第二章　附则\n本章适用于乙。\n第二条　乙。\n"
    )
    problems = split(text, "legal_zh").problems
    assert problems == ["text under heading 第二章　附则 before its first article: 本章适用于乙。"]


def test_legal_profile_reports_heading_gap():
    text = "第一章　总则\n第一条　甲。\n第三章　附则\n第二条　乙。\n"
    assert any("heading 第三章" in p for p in split(text, "legal_zh").problems)


def test_article_reference_at_line_start_is_not_an_article():
    text = "第一条　甲。\n第一条规定的事项，另行规定。\n第二条　乙。\n"
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert len(r.provisions) == 2
    assert "另行规定" in r.provisions[0].body


def test_windows_line_ends_and_bom():
    r = split("﻿第一条　甲。\r\n第二条　乙。\r\n", "legal_zh")
    assert r.ok and len(r.provisions) == 2


def test_legal_pinpoint(read):
    body = split(read("law_v1.txt"), "legal_zh").provisions[2].body
    pp = get_profile("legal_zh").pinpoint
    assert pp(body, ["第一款"]) == "档案工作实行统一管理、分级负责的原则。"
    assert (pp(body, ["第二款"]) or "").startswith("档案管理人员应当具备下列条件：\n（一）")
    assert pp(body, ["第二款", "第二项"]) == "（二）遵守保密纪律；"
    assert pp(body, ["第三项"]) == "（三）具有相应的专业能力。"
    assert pp(body, ["第三款"]) == "单位负责人对本单位档案的真实性负责。"
    assert pp(body, ["第四款"]) is None


def test_decimal_profile(read):
    r = split(read("standard.txt"), "decimal")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["1.0.1", "1.0.2", "2.0.1", "3.1.1", "3.1.2", "3.2.1", "A.0.1"]
    p = r.provisions[4]
    assert p.heading_path == "3 基本规定 / 3.1 一般规定"
    assert "3 应设置不少于2个安全出口" in p.body  # numbered items stay inside the clause
    assert get_profile("decimal").pinpoint(p.body, ["第2款"]) == "2 货架之间的距离不应小于1.2m；"


def test_decimal_profile_reports_gap():
    text = "1 总则\n1.0.1 甲。\n1.0.3 丙。\n"
    assert any("expected 1..2" in p for p in split(text, "decimal").problems)


def test_headings_profile(read):
    text = read("paper.md")
    r = split(text, "headings")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == [
        "Introduction",
        "Methods",
        "Methods/Sample",
        "Methods/Sample~2",
        "Results",
    ]
    assert "not a heading" in r.provisions[-1].body
    assert "".join(s.raw for s in r.segments) == text


def test_headings_profile_reports_jump():
    assert split("# A\n\n### C\n", "headings").problems


def test_no_provisions_is_a_problem():
    assert "no provisions found" in split("只是一段文字。\n", "legal_zh").problems


def test_unknown_profile():
    with pytest.raises(KeyError):
        split("x", "nope")


def test_legal_zh_arabic_article_numbers_get_chinese_paths():
    r = split("第一章　总则\n第1条　为了测试，制定本办法。\n第1条之1　补充规定。\n", "legal_zh")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["第一条", "第一条之一"]
    r = split("第1条　为了测试，制定本办法。\n第2条　本办法自公布之日起施行。\n", "legal_zh")
    assert r.ok
    assert [(p.path, p.number) for p in r.provisions] == [("第一条", "第1条"), ("第二条", "第2条")]
    r = split("第1条　甲。\n第一条　乙。\n", "legal_zh")
    assert not r.ok  # the same article twice, however it is written


def test_decimal_list_item_is_not_taken_for_the_next_chapter():
    text = (
        "1 总则\n"
        "1.0.1 为了测试，制定本标准。\n"
        "1.0.2 本标准适用于下列档案：\n"
        "1 纸质档案\n"
        "2 电子档案\n"
        "3 声像档案\n"
        "2 术语\n"
        "2.0.1 档案\n"
        "测试用的记录。\n"
    )
    r = split(text, "decimal")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["1.0.1", "1.0.2", "2.0.1"]
    assert "3 声像档案" in r.provisions[1].body
    assert r.provisions[2].heading_path == "2 术语"


def test_pinpoints_that_are_not_numerals_find_nothing():
    body = "第十条　甲。\n乙。\n"
    assert get_profile("legal_zh").pinpoint(body, ["第万款"]) is None
    assert get_profile("legal_zh").pinpoint(body, ["第二款"]) == "乙。"
    r = split("第0条　零。\n第1条　一。\n", "legal_zh")
    assert [p.path for p in r.provisions] == ["第一条"] and r.provisions[0].number == "第1条"


def test_legal_zh_chapters_may_run_on_through_a_book():
    # The Civil Code numbers chapters through each book; the Civil Procedure Law through the whole law.
    text = (
        "第一编　总则\n第一章　基本规定\n第一条　甲。\n第二章　自然人\n第二条　乙。\n"
        "第二编　分则\n第三章　一般规定\n第三条　丙。\n"
        "第三编　附编\n第一章　一般规定\n第四条　丁。\n"
    )
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert r.provisions[2].heading_path == "第二编 分则 / 第三章 一般规定"
    # Still a gap: neither from 1 nor on from the last chapter.
    r = split(text.replace("第三章　一般规定", "第五章　一般规定"), "legal_zh")
    assert any("heading 第五章" in p for p in r.problems)


def test_legal_zh_supplementary_heading_is_not_part_of_the_last_article():
    text = (
        "目录\n第一章　总则\n第二章　罚则\n附　　则\n\n"
        "第一章　总则\n第一条　甲。\n第二章　罚则\n第二条　乙。\n附　　则\n第三条　本法自公布之日起施行。\n"
    )
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert r.provisions[1].body == "第二条　乙。"
    assert r.provisions[2].heading_path == "附则"


def test_legal_zh_wrapped_heading_title():
    text = (
        "目录\n第一章　总则\n第二章　犯罪嫌疑人、被告人逃匿、死亡案件\n违法所得的没收程序\n\n"
        "第一章　总　　则\n第一条　甲。\n"
        "第二章　犯罪嫌疑人、被告人逃匿、死亡案件\n违法所得的没收程序\n第二条　乙。\n"
    )
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert r.provisions[0].heading_path == "第一章 总则"
    assert r.provisions[1].heading_path == "第二章 犯罪嫌疑人、被告人逃匿、死亡案件违法所得的没收程序"
    assert "".join(s.raw for s in r.segments) == text
    # A sentence under a heading is still text in no provision, however short.
    r = split("第一章　总则\n第一条　甲。\n第二章　附则\n本章适用于乙。\n第二条　乙。\n", "legal_zh")
    assert any("text under heading" in p for p in r.problems)


def test_legal_zh_annexes_after_the_last_article():
    text = (
        "第一条　甲。\n第二条　本法自公布之日起施行。列于附件一的决定予以废止。\n\n"
        "附件一\n下列决定予以废止：\n1.关于甲的决定\n"
        "附件二\n下列决定予以保留：\n1.关于乙的决定\n"
    )
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["第一条", "第二条", "附件一", "附件二"]
    assert r.provisions[1].body.endswith("予以废止。")
    # A rate table printed after the last article with a title and no 附件 line.
    text = (
        "第一条　税率见本法所附税率表。\n第二条　本法自公布之日起施行。\n\n\n"
        "税率表一（综合所得适用）\n级数\t全年应纳税所得额\t税率（%）\n1\t不超过36000元的\t3\n"
    )
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["第一条", "第二条", "税率表一（综合所得适用）"]
    # An appendix with a note in brackets, as auditing standards print them.
    r = split("第一条　甲。\n第二条　乙。\n附录（参见本准则第一条）\n示例\n", "legal_zh")
    assert [p.path for p in r.provisions] == ["第一条", "第二条", "附录"]
    # Before the last article such a line is the article's own text.
    r = split("第一条　甲：\n附件一\n第二条　乙。\n", "legal_zh")
    assert [p.path for p in r.provisions] == ["第一条", "第二条"]


def test_legal_zh_zero_width_lines_are_blank():
    # Word files from the national database put a zero-width space on otherwise empty lines.
    text = "目录\n第一章　总则\n第二章　附则\n\u200b\n第一章　总则\n\u200b\n第一条　甲。\n第二章　附则\n\u200b\n第二条　乙。\n"
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert r.provisions[0].heading_path == "第一章 总则"


def test_legal_zh_title_repeated_after_the_table_of_contents():
    text = "某某法\n目录\n第一章　总则\n第二章　附则\n某某法\n第一章　总则\n第一条　一。\n第二章　附则\n第二条　二。\n"
    r = split(text, "legal_zh")
    assert r.ok, r.problems


def test_legal_zh_table_introduced_by_the_last_article_stays_in_it():
    text = "第一条　甲。\n第二条　标准如下：\n下表所列标准\n档次\t标准\n一\t100\n"
    r = split(text, "legal_zh")
    assert [p.path for p in r.provisions] == ["第一条", "第二条"]
    assert r.provisions[1].body.endswith("一\t100")


def test_legal_zh_first_heading_with_a_wrapped_title():
    text = (
        "某某法\n\n第一章　犯罪嫌疑人、被告人逃匿、死亡案件\n违法所得的没收程序\n第一条　甲。\n"
        "第二章　附则\n第二条　乙。\n"
    )
    r = split(text, "legal_zh")
    assert r.ok, r.problems
    assert r.provisions[0].heading_path == "第一章 犯罪嫌疑人、被告人逃匿、死亡案件违法所得的没收程序"
    assert [s.raw for s in r.segments if s.kind == "front"] == ["某某法\n\n"]


@pytest.mark.parametrize(
    "heading,note",
    [
        ("第二章　附则", "（本章自2020年起适用）"),  # a short heading has not wrapped
        ("第二章　附则", "本章另有说明"),
        ("第二章　监督管理和法律责任", "（本章自2020年起适用）"),  # a title does not go on in brackets
    ],
)
def test_legal_zh_a_note_under_a_heading_is_not_its_title(heading, note):
    r = split(f"第一章　总则\n第一条　甲。\n{heading}\n{note}\n第二条　乙。\n", "legal_zh")
    assert not r.ok and any("text under heading" in p for p in r.problems)
    assert r.provisions[1].heading_path == heading.replace("\u3000", " ")


def test_sections_profile(read):
    text = read("code_chapter.txt")
    r = split(text, "sections")
    assert r.ok, r.problems
    assert "".join(s.raw for s in r.segments) == text
    assert [p.path for p in r.provisions] == ["9.04.010", "9.04.020", "9.04.105", "9.04.210", "9.04.215"]
    first = r.provisions[0]
    assert first.label == "9.04.010" and first.wording == "Purpose.\nThis chapter regulates sheds and fences."
    assert r.provisions[0].heading_path == "Chapter 9.04 SHEDS AND FENCES / PART 100 General."
    assert r.provisions[3].heading_path.endswith("/ PART 200 Amendments to the model code.")
    assert r.segments[0].kind == "front" and r.segments[0].raw == "Title 9 SAMPLE CODE\n"
    # the list of sections is kept with the chapter's heading, not stored
    assert any(s.attrs.get("listing") for s in r.segments)
    # a line of text that starts with a section number is taken for that section: the checks report it
    broken = text.replace("feet. Section 9.04.010", "feet. Section\n9.04.010")
    assert "section 9.04.010 occurs twice" in split(broken, "sections").problems


def test_sections_profile_reports_order_repeat_and_list():
    head = "Chapter 9.04 SHEDS\nSections:\n9.04.010 One.\n9.04.020 Two.\n"
    r = split(head + "9.04.010 One.\nText.\n9.04.030 Three.\nText.\n", "sections")
    assert any("not listed: 9.04.030" in p for p in r.problems)
    assert any("listed, not in the text: 9.04.020" in p for p in r.problems)
    r = split("Chapter 9.04 SHEDS\n9.04.020 Two.\nText.\n9.04.010 One.\nText.\n", "sections")
    assert r.problems == ["section 9.04.010 follows 9.04.020: sections must rise"]
    r = split("Chapter 9.04 SHEDS\n9.04.010 One.\nText.\nPART 2 Late.\n", "sections")
    assert any("heading 'PART 2 Late.' is not followed by a section" in p for p in r.problems)
    assert any(p.startswith("no chapter line") for p in split("No chapter here.\n", "sections").problems)


def test_sections_profile_numbering_schemes():
    # a dashed rule chapter with numbers read as decimals (0107 comes after 010 and before 0110), section numbers
    # alone on their line, and an abbreviation before the number
    text = (
        "Chapter 51-99 WAC\nSAMPLE RULES\n51-99-001\nAuthority.\nText.\n51-99-0107\nSection 107.\nText.\n"
        "WAC 51-99-0110\nReserved.\n51-99-480000\nLast.\n107.2 Not a section: a model code number.\n"
    )
    r = split(text, "sections")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["51-99-001", "51-99-0107", "51-99-0110", "51-99-480000"]
    assert r.provisions[0].heading_path == "Chapter 51-99 WAC SAMPLE RULES"
    # numbers with no leading zero compare as whole numbers, and a letter after the chapter number is part of it
    r = split("30.52A BUILDING\n30.52A.9 Nine.\nText.\n30.52A.10 Ten.\nText.\n30.52A.10A Ten A.\nText.\n", "sections")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["30.52A.9", "30.52A.10", "30.52A.10A"]


def test_sections_pinpoint(read):
    from citata.split import get_profile

    r = split(read("code_chapter.txt"), "sections")
    body = r.provisions[3].body
    prof = get_profile("sections")
    assert prof.pinpoint(body, ["105.2"]) == (
        "105.2 Work exempt from permit. The following work is exempt:\n1. Fences not over 7 feet high.\n"
        "2. Sheds not over 200 square feet."
    )
    assert (prof.pinpoint(body, ["105.2.1"]) or "").startswith("105.2.1 Emergency repairs.")
    assert prof.pinpoint(body, ["105.9"]) is None
    assert prof.pinpoint(body, ["A"]) is None


def test_sections_prose_heading_full_stop_and_prefixed_label():
    # a wrapped sentence starting "Article 3 of" stays in its section; a number with a full stop is a section
    text = (
        "Chapter 9.04\n9.04.010 Purpose.\nThe following amends\nArticle 3 of the model code as shown.\n"
        "9.04.020. Two.\nText.\nARTICLE II - DEFINITIONS\n9.04.030 Three.\nText.\n"
    )
    r = split(text, "sections")
    assert r.ok, r.problems
    assert [p.path for p in r.provisions] == ["9.04.010", "9.04.020", "9.04.030"]
    assert r.provisions[0].body.endswith("Article 3 of the model code as shown.")
    assert r.provisions[1].label == "9.04.020." and r.provisions[1].wording == "Two.\nText."
    assert r.provisions[2].heading_path == "Chapter 9.04 / ARTICLE II - DEFINITIONS"
    # the label carries the prefix, so a renumbered section keeps the same wording
    old = split("Chapter 51-99 WAC\nWAC 51-99-0110 Reserved.\n", "sections").provisions[0]
    new = split("Chapter 51-99 WAC\nWAC 51-99-0120 Reserved.\n", "sections").provisions[0]
    assert old.label == "WAC 51-99-0110" and old.wording_hash == new.wording_hash
