"""The one tokeniser citata runs itself: `cjk_bigram`, for Chinese, Japanese and Korean corpora on a server without
ParadeDB. Every other language is tokenised by the database (see `citata.search`).

Han, kana and hangul runs become overlapping bigrams, and each character is also indexed alone so a one-character
query still matches; Latin words and numbers inside such text are lower-cased words. It needs no dictionary, so it
never misses a word a dictionary does not know; the cost is some false matches across word boundaries, which the
phrase query (bigrams in sequence) limits. The same functions cut the indexed text and the query, so they agree.
Tokens become tsvector and tsquery lexemes directly, with no text search configuration.
"""

from __future__ import annotations

import re
import unicodedata

# Kana, 〇, CJK unified ideographs (extension A, and B onward: U+20000..U+323AF), hangul, compatibility ideographs.
RE_CJK = re.compile(r"[\u3040-\u30ff\u3007\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U000323af]+")
RE_WORD = re.compile(r"[0-9A-Za-zÀ-ɏ]+(?:[.'][0-9A-Za-zÀ-ɏ]+)*")
RE_RUN = re.compile(RE_CJK.pattern + "|" + RE_WORD.pattern)

NAME = "cjk_bigram"


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def runs(text: str) -> list[list[str]]:
    """Split text into runs; each run is a sequence of tokens whose order matters for a phrase match.
    A CJK run of n characters gives n-1 bigrams (one unigram if n == 1)."""
    out = []
    for m in RE_RUN.finditer(_norm(text)):
        r = m.group(0)
        if RE_CJK.fullmatch(r):
            out.append([r] if len(r) == 1 else [r[i : i + 2] for i in range(len(r) - 1)])
        else:
            out.append([r])
    return out


def _quote(lexeme: str) -> str:
    return "'" + lexeme.replace("\\", "\\\\").replace("'", "''") + "'"


# PostgreSQL's tsvector keeps positions up to 16383 and at most 256 positions per lexeme. Past either limit a
# phrase can no longer be matched (later tokens share the last position, or lose theirs). `limit_exceeded` says when
# a text goes past them, so a load can warn instead of losing matches without a word.
MAX_POSITION = 16383
MAX_POSITIONS_PER_LEXEME = 256


def _lexemes(parts: list[tuple[str, str]]) -> tuple[dict[str, list[str]], int]:
    """Lexemes with their weighted positions, and the last position used (uncapped)."""
    pos = 1
    lex: dict[str, list[str]] = {}
    for weight, text in parts:
        for m in RE_RUN.finditer(_norm(text)):
            r = m.group(0)
            if RE_CJK.fullmatch(r):
                for i, ch in enumerate(r):
                    p = min(pos + i, MAX_POSITION)
                    lex.setdefault(ch, []).append(f"{p}{weight}")
                    if i + 1 < len(r):
                        lex.setdefault(r[i : i + 2], []).append(f"{p}{weight}")
                pos += len(r) + 1
            else:
                lex.setdefault(r, []).append(f"{min(pos, MAX_POSITION)}{weight}")
                pos += 2
    return lex, pos


def tsvector_literal(parts: list[tuple[str, str]]) -> str:
    """A tsvector literal for weighted text: parts are (weight A-D, text). Positions follow reading order, with a
    gap between runs so a phrase never matches across them."""
    lex, _ = _lexemes(parts)
    return " ".join(f"{_quote(k)}:{','.join(v[:MAX_POSITIONS_PER_LEXEME])}" for k, v in lex.items())


def limit_exceeded(parts: list[tuple[str, str]]) -> str | None:
    """Why phrase search will miss matches in this text under cjk_bigram, or None if it will not."""
    lex, last = _lexemes(parts)
    if last > MAX_POSITION:
        return f"past position {MAX_POSITION} of {last} (roughly that many characters), phrases cannot be matched"
    crowded = sorted((k for k, v in lex.items() if len(v) > MAX_POSITIONS_PER_LEXEME), key=lambda k: -len(lex[k]))
    if crowded:
        return (
            f"{', '.join(crowded[:5])} occur more than {MAX_POSITIONS_PER_LEXEME} times; "
            "phrases using their later occurrences cannot be matched"
        )
    return None


def tsquery_literal(terms: list[list[str]]) -> str | None:
    """A tsquery literal: every term must match (AND); a term matches if any of its alternatives (the word and
    its synonyms) matches as a phrase. None if nothing in the query can be searched."""
    ands = []
    for alts in terms:
        ors = []
        for alt in alts:
            phrases = ["(" + " <-> ".join(_quote(t) for t in run) + ")" for run in runs(alt)]
            if phrases:
                ors.append("(" + " & ".join(phrases) + ")")
        if ors:
            ands.append("(" + " | ".join(dict.fromkeys(ors)) + ")")
    return " & ".join(ands) or None


def query_words(query: str) -> list[str]:
    """Words of a query as the user wrote them: space separated, quotes keep a phrase together."""
    return [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', query)]
