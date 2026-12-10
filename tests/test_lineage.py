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
