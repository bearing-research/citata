"""Pairing the provisions of two versions when articles are renumbered (`citata.lineage`), without a database."""

import hashlib

from citata.lineage import match
from citata.split import split


def _rows(*items):
    return [
        {"path": path, "body": body, "wording_hash": hashlib.sha256(body.encode()).hexdigest()} for path, body in items
    ]


def test_wording_leaves_out_the_label(texts):
    a = split("第1条　为了测试，制定本办法。\n第2条　本办法自公布之日起施行。\n", "legal_zh").provisions
    b = split("第一条　为了测试，制定本办法。\n第二条　本办法自公布之日起施行。\n", "legal_zh").provisions
    assert [s.path for s in a] == [s.path for s in b]
    assert a[0].body_hash != b[0].body_hash and a[0].wording_hash == b[0].wording_hash
    d = split((texts / "standard.txt").read_text(), "decimal").provisions[0]
    assert d.label == d.path and not d.wording.startswith(d.path)
    h = split((texts / "paper.md").read_text(), "headings").provisions[0]
    assert h.label and h.label.startswith("#") and not h.wording.startswith("#")


def test_identical_wording_twice_is_not_taken_for_a_move():
    old = _rows(("一", "本条删除。"), ("二", "本条删除。"), ("三", "其他规定。"))
    new = _rows(("一", "新增规定。"), ("二", "本条删除。"), ("三", "本条删除。"), ("四", "其他规定。"))
    m = match(old, new).changes()
    # 二 stays put. The words of 一 occur twice in the new version, so it is not paired with 三 by them; it keeps
    # its place, reworded.
    assert m["moved"] == [{"from": "三", "to": "四", "text_changed": False}]
    assert m["removed"] == [] and m["added"] == ["三"] and m["changed"] == ["一"]


def test_a_rewritten_article_in_its_place_is_changed():
    old = _rows(("一", "甲乙丙丁戊己庚辛"), ("二", "完全不同的旧文字"))
    new = _rows(("一", "甲乙丙丁戊己庚辛"), ("二", "全新撰写的条文内容"))
    assert match(old, new).changes() == {"added": [], "removed": [], "changed": ["二"], "moved": []}


def _law(*bodies):
    """Rows of a law whose articles are numbered in order: path and label 第N条 as the splitter writes them."""
    text = "".join(f"第{n}条　{b}\n" for n, b in enumerate(bodies, 1))
    return [
        {"path": s.path, "body": s.body, "number": s.number, "wording_hash": s.wording_hash}
        for s in split(text, "legal_zh").provisions
    ]


def test_a_short_article_renumbered_and_reworded_is_still_followed():
    fill = [f"这是第{c}个用来占位的条文。" for c in "甲乙丙丁戊己庚辛"]
    old = _law(*fill, "禁止伪造档案。")
    new = _law("新增的一条规定在最前面。", "新增的第二条规定。", *fill, "禁止伪造、变造档案。")
    m = match(old, new).changes()
    # 第九条 to 第十一条: the longer number must not count against the five words they share.
    assert {"from": "第九条", "to": "第十一条", "text_changed": True} in m["moved"]
    assert m["removed"] == [] and m["added"] == ["第一条", "第二条"]


def test_an_article_inserted_at_a_rewritten_articles_number_is_not_its_new_form():
    old = _law(
        "总则的规定保持不变。", "第二条的内容也不变。", "档案应当妥善保管并定期检查。", "本办法自公布之日起施行。"
    )
    new = _law(
        "总则的规定保持不变。",
        "第二条的内容也不变。",
        "单位应当设立专门机构。",  # inserted
        "各类材料须由专人负责存放，每季度核对一次。",  # the old 第三条, rewritten beyond recognition
        "本办法自公布之日起施行。",
    )
    m = match(old, new).changes()
    assert m["changed"] == [] and m["removed"] == ["第三条"] and m["added"] == ["第三条", "第四条"]
    assert m["moved"] == [{"from": "第四条", "to": "第五条", "text_changed": False}]


def test_repeated_wording_is_not_paired_by_similar_text():
    old = _rows(("一", "本条删除。"), ("二", "本条删除。"), ("三", "其他规定保持原样。"))
    new = _rows(("一", "本条已删除。"), ("三", "其他规定保持原样。"))
    m = match(old, new).changes()
    assert m["moved"] == [] and m["changed"] == ["一"] and m["removed"] == ["二"]


def test_a_retitled_section_is_reworded():
    def rows(md):
        return [
            {"path": s.path, "body": s.body, "number": s.number, "wording_hash": s.wording_hash}
            for s in split(md, "headings").provisions
        ]

    old = rows("# Paper\n\nIntro text of the paper.\n\n## Scope\n\nThe same text stays here in both versions.\n")
    new = rows("# Paper\n\nIntro text of the paper.\n\n## Coverage\n\nThe same text stays here in both versions.\n")
    assert match(old, new).changes()["moved"] == [{"from": "Paper/Scope", "to": "Paper/Coverage", "text_changed": True}]


def test_the_most_similar_article_wins_over_the_same_number():
    """Two neighbouring clauses share boilerplate. An article is inserted before them and both are lightly
    reworded: each old clause is still more than half like the new clause under its old number, but it is the
    clause one number on."""
    common = "违反本办法规定的，由主管机关责令限期改正，给予警告，可以并处罚款；"
    nine, ten = common + "拒不移交档案的，对直接责任人员依法给予处分。", common + "擅自销毁档案的，依法追究刑事责任。"
    old = _rows(("八", "档案应当妥善保管。"), ("九", nine), ("十", ten))
    new = _rows(
        ("八", "新增加的一条，与其他各条都不相同。"),
        ("九", "档案应当妥善保管。"),
        ("十", nine.replace("限期改正", "改正")),
        ("十一", ten.replace("限期改正", "改正")),
    )
    m = match(old, new)
    assert [(p.old, p.new) for p in m.pairs] == [("八", "九"), ("九", "十"), ("十", "十一")]
    assert m.added == ["八"] and m.removed == []


def test_similarity_leaves_out_heading_marks():
    from citata.lineage import similarity, wording

    assert wording({"body": "## Methods\nWe count.", "number": None}) == "Methods\nWe count."
    assert (
        similarity(
            {"body": "## Methods\nWe count.", "number": None}, {"body": "### Methods\nWe count.", "number": None}
        )
        == 1.0
    )
    assert wording({"body": "第九条　本办法自公布之日起施行。", "number": "第九条"}) == "本办法自公布之日起施行。"
