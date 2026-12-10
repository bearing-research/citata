"""The one tokeniser citata runs itself: `cjk_bigram`, for Chinese, Japanese and Korean corpora on a server without
ParadeDB. Every other language is tokenised by the database (see `citata.search`).

Han, kana and hangul runs become overlapping bigrams, and each character is also indexed alone so a one-character
query still matches; Latin words and numbers inside such text are lower-cased words, and a number that touches the
characters around it (30日, 第10条) is part of the same phrase. It needs no dictionary, so it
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


def phrases(text: str) -> list[list[tuple[str, int]]]:
    """Split text into phrases: runs that touch (a number and the characters next to it, 30日 or 第10条) form one
    phrase, and runs apart (a space, a punctuation mark between them) are separate phrases. Each token comes with
    its position in the phrase, as the index numbers it: a CJK run of n characters gives n-1 bigrams (one unigram
    if n == 1) and takes n positions, a word takes one."""
    out: list[list[tuple[str, int]]] = []
    end = None
    for m in RE_RUN.finditer(_norm(text)):
        if m.start() != end:
            out.append([])
            at = 0
        r = m.group(0)
        if RE_CJK.fullmatch(r):
            grams = [r] if len(r) == 1 else [r[i : i + 2] for i in range(len(r) - 1)]
            out[-1] += [(g, at + i) for i, g in enumerate(grams)]
            at += len(r)
        else:
            out[-1].append((r, at))
            at += 1
        end = m.end()
    return out


def runs(text: str) -> list[list[str]]:
    """The tokens of each phrase of text (see `phrases`), in order."""
    return [[t for t, _ in p] for p in phrases(text)]


def _quote(lexeme: str) -> str:
    return "'" + lexeme.replace("\\", "\\\\").replace("'", "''") + "'"


# PostgreSQL's tsvector keeps positions up to 16383 and at most 256 positions per lexeme. Past either limit a
# phrase can no longer be matched (later tokens share the last position, or lose theirs). `limit_exceeded` says when
# a text goes past them, so a load can warn instead of losing matches without a word.
MAX_POSITION = 16383
MAX_POSITIONS_PER_LEXEME = 256


def _lexemes(parts: list[tuple[str, str]]) -> tuple[dict[str, list[str]], int]:
    """Lexemes with their weighted positions, and the last position used (uncapped). Runs that touch take
    consecutive positions; runs apart, and parts, are a position apart, so a phrase never matches across them."""
    pos = 1
    lex: dict[str, list[str]] = {}
    for weight, text in parts:
        end = None
        for m in RE_RUN.finditer(_norm(text)):
            if end is not None and m.start() != end:
                pos += 1
            r = m.group(0)
            if RE_CJK.fullmatch(r):
                for i, ch in enumerate(r):
                    p = min(pos + i, MAX_POSITION)
                    lex.setdefault(ch, []).append(f"{p}{weight}")
                    if i + 1 < len(r):
                        lex.setdefault(r[i : i + 2], []).append(f"{p}{weight}")
                pos += len(r)
            else:
                lex.setdefault(r, []).append(f"{min(pos, MAX_POSITION)}{weight}")
                pos += 1
            end = m.end()
        pos += 1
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


def _phrase(tokens: list[tuple[str, int]]) -> str:
    """A tsquery phrase: each token at its distance from the one before (<-> is <1>)."""
    out = _quote(tokens[0][0])
    for (_, a), (t, b) in zip(tokens, tokens[1:], strict=False):
        out += (" <-> " if b - a == 1 else f" <{b - a}> ") + _quote(t)
    return "(" + out + ")"


def tsquery_literal(terms: list[list[str]], any_token: bool = False) -> str | None:
    """A tsquery literal: every term must match (AND); a term matches if any of its alternatives (the word and
    its synonyms) matches as a phrase. With any_token, any token of any alternative of any term matches (OR), for
    text typed as a sentence. None if nothing in the query can be searched."""
    if any_token:
        tokens = dict.fromkeys(_quote(t) for alts in terms for alt in alts for run in runs(alt) for t in run)
        return " | ".join(tokens) or None
    ands = []
    for alts in terms:
        ors = []
        for alt in alts:
            found = [_phrase(p) for p in phrases(alt)]
            if found:
                ors.append("(" + " & ".join(found) + ")")
        if ors:
            ands.append("(" + " | ".join(dict.fromkeys(ors)) + ")")
    return " & ".join(ands) or None


def query_words(query: str) -> list[str]:
    """Words of a query as the user wrote them: space separated, quotes keep a phrase together."""
    return [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', query)]
