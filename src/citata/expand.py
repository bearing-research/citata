"""Term expansion for expand_question: from provisions an agent has judged to answer part of a question, the words most
likely to lead to the next provision it needs, and the provisions each of those words finds.

Some questions need two provisions, and the second shares words with the first but not with the question: the
article that sets the penalty for a duty names the duty, not the question's words. Full-text search on the question
misses it; a search on the right word from the first article finds it. This module picks those words without a
model. The idea is from SAG2 (Wu, Liang and Li, arXiv 2610.22588, 2026), whose query-time decision model is replaced
here by the agent: the agent chooses the seeds, citata only ranks their words and searches with them.

A seed's word is ranked by how often it occurs in the seed, how rare it is in the corpus, and how much of the
question the sentences holding it share:

    priority(t) = max over seeds d of  (1 + log tf(t, d)) * idf(t) * (1 + g(t, d))
    g(t, d)     = max over sentences s of d holding t of  sum of idf(v) for the question's tokens v in s, v != t
    idf(t)      = log(1 + (N - df(t) + 0.5) / (df(t) + 0.5))       (BM25's, over the corpus's N provisions)

Only body sentences count. A token of the question itself, a token no provision holds, a number, a token of
punctuation alone and a lone CJK character are never chosen: the first is what search already did, the rest lead
nowhere. Each chosen word is searched alone, and the lists are interleaved, best word first, so that every word
gets a place in the result instead of the commonest word filling it.

Tokens are the index's own (`citata.search.text_tokens`): bigrams for cjk_bigram, stemmed lexemes for pg:<config>,
the same for bm25:<name> (bm25:cjk_bigram, bm25:<config>), the field tokenizer's tokens for pdb:<name>. How well this works has been measured once, on Chinese laws and
auditing standards with questions written for the purpose (see AGENTS.md).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass

from citata.numerals import cn2int
from citata.tokenize import RE_CJK

# Characters that continue a number: a reference to 第十条 must not match inside 第一百一十条 or 第十条之一, nor 3.1
# inside 3.1.2.
NUMERAL = "0-9零〇一二三四五六七八九十百千"

# Sentence ends: CJK full stops and semicolons, line ends, and Latin ones followed by white space.
RE_SENTENCE_END = re.compile(r"[。！？；\n]+|(?<=[.!?;])\s+")
RE_HAS_LETTER = re.compile(r"[^\W\d_]")


def sentences(text: str) -> list[str]:
    return [s for s in (x.strip() for x in RE_SENTENCE_END.split(text)) if s]


def idf(n: int, df: int) -> float:
    return math.log(1 + (n - df + 0.5) / (df + 0.5))


def eligible(token: str) -> bool:
    """Whether a token can lead anywhere: it has a letter, and is not one CJK character alone."""
    return bool(RE_HAS_LETTER.search(token)) and not (len(token) == 1 and RE_CJK.fullmatch(token))


@dataclass(frozen=True)
class Term:
    token: str
    priority: float
    df: int
    seed: int  # index of the seed whose sentences gave the term its priority


def choose(
    seeds: list[list[list[str]]],
    question: list[str],
    n: int,
    df: dict[str, int],
    limit: int | None = None,
    dead: Collection[str] = (),
) -> list[Term]:
    """The terms of highest priority, at most `limit`. `seeds` holds each seed's body sentences, each as its tokens;
    `question` is the question's tokens; `n` and `df` are the corpus's size and each token's document frequency;
    `dead` are tokens that can find nothing but the seeds."""
    q = {t for t in question if df.get(t)}
    q_idf = {t: idf(n, df[t]) for t in q}
    best: dict[str, Term] = {}
    for i, sents in enumerate(seeds):
        tf = Counter(t for s in sents for t in s)
        shared: dict[str, float] = {}  # g(t, d): the best question overlap of a sentence holding t
        for s in sents:
            here = set(s)
            overlap = sum(q_idf[v] for v in here & q)
            for t in here:
                g = overlap - q_idf.get(t, 0.0)
                if g > shared.get(t, -1.0):
                    shared[t] = g
        for t, k in tf.items():
            if t in q or t in dead or not df.get(t) or not eligible(t):
                continue
            p = (1 + math.log(k)) * idf(n, df[t]) * (1 + shared[t])
            if t not in best or p > best[t].priority:
                best[t] = Term(t, p, df[t], i)
    return sorted(best.values(), key=lambda x: (-x.priority, x.token))[:limit]


def interleave(lists: list[list[int]], skip: set[int], limit: int) -> list[tuple[int, int]]:
    """Round robin over the lists (best list first), each item once, none in `skip`: (item, index of its list),
    at most `limit`."""
    out: list[tuple[int, int]] = []
    seen = set(skip)
    depth = max((len(x) for x in lists), default=0)
    for r in range(depth):
        for i, lst in enumerate(lists):
            if r < len(lst) and lst[r] not in seen:
                seen.add(lst[r])
                out.append((lst[r], i))
                if len(out) >= limit:
                    return out
    return out


RE_LEGAL_PATH = re.compile(r"第[零〇一二三四五六七八九十百千]+条(?:之[一二三四五六七八九十]+)?")
RE_DOTTED_PATH = re.compile(r"(?:\d+|[A-Z])(?:[.-]\d+[A-Za-z]?)+")  # 3.1.2, 16.04.010, 51-50-0107, A.0.1
RE_DATE = re.compile(r"\d{4}[.-]\d{1,2}[.-]\d{1,2}")


def numbered(path: str) -> bool:
    """Whether a provision's path is a number that text can cite: an article (第十条, 第六条之一), or a number with at
    least two parts (3.1.2, 16.04.010, 51-50-0107). A lone integer (a chapter 3) is not: every 3 in a text would
    cite it. Heading chains are not either."""
    return bool(RE_LEGAL_PATH.fullmatch(path) or (RE_DOTTED_PATH.fullmatch(path) and not RE_DATE.fullmatch(path)))


FULL_WIDTH = str.maketrans("0123456789", "０１２３４５６７８９")


def digit_forms(path: str) -> list[str]:
    """The ways text may write a provision's number: the path itself and, for an article, in digits and in
    full-width digits (第二十八条, 第28条, 第２８条)."""
    d = digit_form(path)
    return list(dict.fromkeys([path, *([d, d.translate(FULL_WIDTH)] if d else [])]))


def digit_form(path: str) -> str | None:
    """An article path as text may also write it, in digits (第二十八条 as 第28条), or None."""
    m = re.fullmatch(r"第([零〇一二三四五六七八九十百千]+)条(之[一二三四五六七八九十]+)?", path)
    if not m:
        return None
    try:
        return f"第{cn2int(m.group(1))}条{m.group(2) or ''}"
    except ValueError:
        return None


# A number that names something other than a provision: a table, figure or formula (表3.1, 图2), a multiple or a
# share (1.5倍, 2.5%), or a date (2024-01-15).
RE_NOT_PROVISION_BEFORE = re.compile(r"(?:表|图|式|附表|附图|Table|Figure|Fig\.|Eq\.|Equation)\s*$")
RE_NOT_PROVISION_AFTER = re.compile(r"\s*(?:倍|%|％|‰|年|月|日|times\b)")


def mentions(text: str, path: str) -> list[int]:
    """Where text cites the provision numbered `path`: each start, other than the text's own label at its start,
    with no digit or numeral joined on either side."""
    pat = re.compile(rf"(?<![{NUMERAL}.A-Za-z]){re.escape(path)}(?![{NUMERAL}]|\.\d|之)")
    return [
        m.start()
        for m in pat.finditer(text)
        if m.start() > 0
        and not RE_NOT_PROVISION_BEFORE.search(text[: m.start()])
        and not RE_NOT_PROVISION_AFTER.match(text, m.end())
    ]


# A citation just before another, joined to it (《证券法》第二十条、第二十一条): the later one names the same work.
RE_CITATION_BEFORE = re.compile(
    r"(?:第[零〇一二三四五六七八九十百千]+条(?:之[一二三四五六七八九十]+)?(?:第[零〇一二三四五六七八九十百千]+款)?"
    r"(?:第[（(]?[零〇一二三四五六七八九十百千]+[）)]?项)?|(?:\d+|[A-Z])(?:[.-]\d+[A-Za-z]?)+)\s*[、和及或至与]\s*$"
)
# The same work named in words (本法第三条), and the end of a title written plainly (民法典第一百四十三条): Chinese
# legal usage. A plainly written title the knowledge base does not hold is told apart from the same work by these.
# 该法 ("that law") points back to a law named before it, not to the same work: it counts as a title not held.
RE_THIS_WORK = re.compile(r"本(?:法|条例|准则|办法|细则|规定|决定|解释|规则|标准|规范)$")
# What may stand before a title written plainly: the title starts there, so 保险法 is not read inside 社会保险法.
RE_BEFORE_TITLE = re.compile(r"(?:^|[^\u4e00-\u9fff]|依照|依据|根据|按照|参照|适用|违反|对照|执行|和|与|及|或)$")
RE_TITLE_END = re.compile(r"[\u4e00-\u9fff]{2,}(?:法|法典|条例|准则|办法|细则|规定|决定|解释|规则|标准|规范)$")
UNKNOWN = "\0unknown"  # cited_title's answer for a title the knowledge base does not hold


def cited_title(text: str, at: int, titles: Collection[str] = ()) -> str | None:
    """The title a citation at `at` names, if it follows one directly (《...》第二十八条, or one of `titles` written
    plainly: 企业所得税法第二十六条), or follows such a citation in a list (、第二十一条); UNKNOWN if it follows
    what looks like a title that is not in `titles` (民法典第一百四十三条); else None: the citation is then to
    the same work."""
    before = text[:at].rstrip()
    while m := RE_CITATION_BEFORE.search(before):
        before = before[: m.start()].rstrip()
    m = re.search(r"《([^《》]+)》$", before)
    if m:
        return m.group(1)
    known = [t for t in titles if before.endswith(t) and RE_BEFORE_TITLE.search(before[: len(before) - len(t)])]
    if known:
        return max(known, key=len)
    if RE_THIS_WORK.search(before):
        return None
    return UNKNOWN if RE_TITLE_END.search(before) else None


def citations(text: str) -> list[str]:
    """The provision numbers text cites, each once, in order. Pass text through `cite.arabic_articles` first, so
    that 第28条 is found as 第二十八条."""
    found = [m.group(0) for m in re.finditer(f"{RE_LEGAL_PATH.pattern}|{RE_DOTTED_PATH.pattern}", text)]
    return list(dict.fromkeys(x for x in found if numbered(x)))
