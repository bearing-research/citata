"""Tokenisers for the built-in full-text search, named by `kb.corpus.tokenizer`.

The same function cuts the indexed text and the query, so they always agree. Tokens become PostgreSQL tsvector
lexemes directly (no text search configuration, no dictionary, no extension):

    cjk_bigram   Han, kana and hangul runs as overlapping bigrams plus single characters; Latin words and numbers
                 lower-cased. Needs no dictionary, so it never misses a word a dictionary does not know; the cost
                 is some false matches across word boundaries, which the phrase query (bigrams in sequence) limits.
    simple       Latin words and numbers, lower-cased. For corpora in languages written with spaces.

A tokeniser that a deployment names but this module does not know (such as `jieba` for ParadeDB pg_search) is
refused at load time rather than silently replaced.
"""

from __future__ import annotations

import re
import unicodedata

RE_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]+")
RE_WORD = re.compile(r"[0-9A-Za-zÀ-ɏ]+(?:[.'][0-9A-Za-zÀ-ɏ]+)*")
RE_RUN = re.compile(RE_CJK.pattern + "|" + RE_WORD.pattern)

TOKENIZERS = ("cjk_bigram", "simple")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def runs(text: str, tokenizer: str) -> list[list[str]]:
    """Split text into runs; each run is a sequence of tokens whose order matters for a phrase match.
    A CJK run of n characters gives n-1 bigrams (one unigram if n == 1)."""
    if tokenizer not in TOKENIZERS:
        raise ValueError(f"unknown tokenizer {tokenizer!r}; known: {', '.join(TOKENIZERS)}")
    out = []
    for m in RE_RUN.finditer(_norm(text)):
        r = m.group(0)
        if RE_CJK.fullmatch(r):
            if tokenizer == "simple":
                continue
            out.append([r] if len(r) == 1 else [r[i : i + 2] for i in range(len(r) - 1)])
        else:
            out.append([r])
    return out


def _quote(lexeme: str) -> str:
    return "'" + lexeme.replace("\\", "\\\\").replace("'", "''") + "'"


def tsvector_literal(parts: list[tuple[str, str]], tokenizer: str) -> str:
    """A tsvector literal for weighted text: parts are (weight A-D, text). Positions follow reading order, with a
    gap between runs so a phrase never matches across them. CJK characters are also indexed one by one, so a
    one-character query still finds them."""
    pos = 1
    lex: dict[str, list[str]] = {}
    for weight, text in parts:
        for m in RE_RUN.finditer(_norm(text)):
            r = m.group(0)
            if RE_CJK.fullmatch(r):
                if tokenizer == "simple":
                    continue
                for i, ch in enumerate(r):
                    p = min(pos + i, 16383)
                    lex.setdefault(ch, []).append(f"{p}{weight}")
                    if i + 1 < len(r):
                        lex.setdefault(r[i : i + 2], []).append(f"{p}{weight}")
                pos += len(r) + 1
            else:
                lex.setdefault(r, []).append(f"{min(pos, 16383)}{weight}")
                pos += 2
    return " ".join(f"{_quote(k)}:{','.join(v[:256])}" for k, v in lex.items())


def tsquery_literal(terms: list[list[str]], tokenizer: str) -> str | None:
    """A tsquery literal: every term must match (AND); a term matches if any of its alternatives (the word and
    its synonyms) matches as a phrase. None if nothing in the query can be searched."""
    ands = []
    for alts in terms:
        ors = []
        for alt in alts:
            phrases = ["(" + " <-> ".join(_quote(t) for t in run) + ")" for run in runs(alt, tokenizer)]
            if phrases:
                ors.append("(" + " & ".join(phrases) + ")")
        if ors:
            ands.append("(" + " | ".join(dict.fromkeys(ors)) + ")")
    return " & ".join(ands) or None


def query_words(query: str) -> list[str]:
    """Words of a query as the user wrote them: space separated, quotes keep a phrase together."""
    return [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', query)]
