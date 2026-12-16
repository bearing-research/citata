"""Text normalising for search: the same function rewrites the text that is indexed and every query word, so two
ways of writing the same thing meet in the index. It never touches the stored provisions; quotes, snippets and
citations still show the text as published.

What it does depends on the corpus's language (`kb.corpus.language`). Only Chinese (`zh`, `zh-*`) is normalised
here; every other language is left to the tokenizer (PostgreSQL's text search configurations and ParadeDB's
tokenizers already fold case, width and accents where the language needs it). For Chinese:

- Unicode NFKC: full-width letters, digits and signs become ordinary ones (25％ is 25%, ＡＢ is AB), and
  compatibility ideographs become the unified ones.
- Variant characters that published texts still mix (`VARIANTS`): 帐 is written 账, so 帐簿 finds 账簿. Kept short on
  purpose: a character goes in only where the two forms are used for the same word in current legal and
  accounting texts.
- Numbers written in Chinese numerals become Arabic digits where they count something: after 第 (第十条 is 第10条),
  before a measure word (十年 is 10年, 六十日 is 60日), and in percentages (百分之二十五 is 25%). A numeral not in
  one of those places is left alone, since 一般, 统一 and 十分 are words, not numbers, and so is 一 alone (统一名称,
  上一年度). Amounts keep 万 and 亿 (五万元 is 5万元, as it is usually written in digits); decimals are read (百分之十点五
  is 10.5%). The value is read by `cn2an`. For ParadeDB's dictionary tokenizers only, a measure word followed by 内,
  起, 以, 前, 后 or 止 gets a space after it, in either script, so that jieba cuts 5年内 and 五年内 alike (5, 年, 内);
  cjk_bigram needs no space, and one would lose the bigram 日内 of 三十日内.

Changing what this does changes what the index must hold: bump `VERSION`, and run `citata reindex` afterwards; until
then a search over the corpus warns.
"""

from __future__ import annotations

import re
import unicodedata

import cn2an

VARIANTS = str.maketrans({"帐": "账"})

# Bump when `chinese` changes what it writes: index rows record it (`label`), and a search over rows made with
# another label warns that the index needs `citata reindex`.
VERSION = 1

_DIGITS = "零〇一二两三四五六七八九"
_NUM = f"[{_DIGITS}十百千万亿]+(?:点[{_DIGITS}]+)?"
# Measure words after which a numeral counts something. Single characters that also end common words are left out
# (分 as in 十分, 方 as in 一方面); the list errs towards fewer conversions, since a numeral left alone still matches
# itself.
_UNITS = "年个月日天周条款项章节编目次倍名人家户元岁届期页号级类种份位批件笔张本股"
_RE_NUM = re.compile(rf"百分之({_NUM})|(第)?({_NUM}|[0-9]+(?:\.[0-9]+)?[万亿]?)(小时|个月|[{_UNITS}])?")
# What a dictionary tokenizer (jieba) joins to a measure word before it: 年内, 日起, 年以上. A space after the measure
# word keeps 5年内 and 五年内 cut alike (5, 年, 内); before any other character no space is added, since the measure
# word may begin a word (年度, 人民, 项目).
_JOINS = "内起以前后止"


def _value(numeral: str) -> str | None:
    """The Arabic digits for one numeral, None if it is not a well-formed number (十百, 万一)."""
    if numeral[0].isdigit():
        return numeral
    if len(numeral) > 1 and numeral[-1] in "万亿" and not any(c in "万亿" for c in numeral[:-1]):
        # 五万 is written 5万, as amounts usually are, not 50000.
        head = _value(numeral[:-1])
        return None if head is None else head + numeral[-1]
    try:
        return str(cn2an.cn2an(numeral, "smart"))
    except ValueError:
        return None


def _number(m: re.Match, split: bool) -> str:
    pct, ordinal, num, unit = m.groups()
    if pct:
        v = _value(pct)
        return m.group(0) if v is None else f"{v}%"
    if not (ordinal or unit) or (num == "一" and not ordinal):
        # A numeral that counts nothing, or a bare number: left as written. So is 一 alone before a measure word,
        # which is more often the end of a word (统一, 同一, 上一) than a count: 统一名称 stays as it is.
        return m.group(0)
    v = _value(num)
    if v is None:
        return m.group(0)
    space = " " if split and unit and m.string[m.end() : m.end() + 1] in tuple(_JOINS) else ""
    return f"{ordinal or ''}{v}{unit or ''}{space}"


def chinese(text: str) -> str:
    """Chinese text normalised for search (see the module docstring), for a tokenizer without a dictionary
    (cjk_bigram): no space is added after a measure word, so the bigram 日内 of 三十日内 is still indexed."""
    text = unicodedata.normalize("NFKC", text).translate(VARIANTS)
    return _RE_NUM.sub(lambda m: _number(m, False), text)


def chinese_for_dictionary(text: str) -> str:
    """`chinese`, with a space after a measure word that a dictionary tokenizer would join to what follows (5年内)."""
    text = unicodedata.normalize("NFKC", text).translate(VARIANTS)
    return _RE_NUM.sub(lambda m: _number(m, True), text)


def _chinese(language: str) -> bool:
    lang = language.lower().replace("_", "-")
    return lang == "zh" or lang.startswith("zh-")


def for_language(language: str, tokenizer: str = ""):
    """The normalising function for a corpus: for a language zh, zh-* or zh_* (in any case), `chinese` where the text
    is cut into bigrams (cjk_bigram, bm25:cjk_bigram, or no tokenizer named) and `chinese_for_dictionary` where a
    word splitter cuts it (pdb:<name>, and pg:<config> or bm25:<config> with a configuration such as zhparser or
    jieba); for any other language, the identity."""
    if not _chinese(language):
        return _identity
    return chinese if tokenizer in BIGRAM_TOKENIZERS else chinese_for_dictionary


BIGRAM_TOKENIZERS = ("", "cjk_bigram", "bm25:cjk_bigram")


def _identity(text: str) -> str:
    return text


def label(language: str, tokenizer: str = "") -> str:
    """What an index row records about the normalising its text went through: `zh/<VERSION>` (`zh/<VERSION>/split`
    with the spaces for a dictionary tokenizer), or '' for none."""
    f = for_language(language, tokenizer)
    return "" if f is _identity else f"zh/{VERSION}" + ("/split" if f is chinese_for_dictionary else "")
