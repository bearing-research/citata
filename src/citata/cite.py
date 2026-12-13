"""Citation parser. Turns what a person or an agent writes into a structured reference; resolving it against the
database is the service's job.

Accepted forms:

    KEY@2022-01-05#第十八条          the full citation key: work, version date, provision path
    KEY#第十八条/第二款               no version: the version in force on the session's date
    KEY@2022-01-05  or  KEY          a work or version, no provision
    《某某法》第十八条第二款第三项    a title in book-title marks, then a legal reference
    某某法第18条                      the same without marks; Arabic article numbers become Chinese ones
                                     (legal_zh stores 第1条 as 第一条)
    KEY 5.3.2  or  《标准》第5.3.2条  a decimal clause

A path may name more than the stored provision (第十八条/第二款 where the provision is the article). The service
tries the longest stored path and hands the rest to the profile as a pinpoint.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from citata.numerals import CHARS, int2cn

NUM = f"[{CHARS}0-9]+"
RE_KEY = re.compile(r"^(?P<work>[^\s@#《》]+)(?:@(?P<date>\d{4}-\d{2}-\d{2}))?(?:#(?P<path>[^@#]+))?$")
RE_LEGAL = re.compile(rf"(第{NUM}条(?:之{NUM})?)((?:第{NUM}[款项目])*)$")
RE_DECIMAL = re.compile(r"(?:第)?((?:\d+|[A-Z])(?:\.\d+)+|\d+)(?:条)?((?:第[0-9一二三四五六七八九十]+[款项])*)$")
RE_PART = re.compile(rf"第{NUM}[款项目]")


@dataclass
class Citation:
    work: str | None = None  # a citation key
    title: str | None = None  # or a title, to be looked up
    version_date: dt.date | None = None
    path: list[str] = field(default_factory=list)  # provision path components, pinpoints included
    strict: bool = False  # written as KEY@DATE or KEY#PATH: `work` is a citation key, never a title

    @property
    def path_str(self) -> str:
        return "/".join(self.path)

    def key(self) -> str:
        out = self.work or f"《{self.title}》"
        if self.version_date:
            out += "@" + self.version_date.isoformat()
        if self.path:
            out += "#" + self.path_str
        return out


def _cn(digits: str) -> str:
    """Arabic digits as a Chinese numeral; digits no article can have (0, or past 99 999 999) stay as they are,
    so the reference simply finds nothing."""
    try:
        return int2cn(int(digits))
    except ValueError:
        return digits


def arabic_articles(s: str) -> str:
    """Article, paragraph, item, chapter and section numbers written in digits (第28条) in Chinese numerals, as
    `legal_zh` stores paths (第二十八条)."""
    s = re.sub(r"第(\d+)(条|款|项|章|节)", lambda m: f"第{_cn(m.group(1))}{m.group(2)}", s)
    return re.sub(r"条之(\d+)", lambda m: f"条之{_cn(m.group(1))}", s)


def _legal_path(s: str) -> list[str] | None:
    m = RE_LEGAL.search(s)
    if not m:
        return None
    return [m.group(1), *RE_PART.findall(m.group(2))]


def parse(text: str) -> Citation | None:
    """Parse a reference, or return None if the text does not look like one."""
    s = re.sub(r"[\s　]+", " ", text).strip()
    if not s:
        return None
    m = RE_KEY.match(s)
    if m and ("@" in s or "#" in s):
        try:
            date = dt.date.fromisoformat(m.group("date")) if m.group("date") else None
        except ValueError:
            return None
        path: list[str] = []
        for p in (m.group("path") or "").split("/"):
            # Only a component that is a legal reference is rewritten (第1条 -> 第一条, as legal_zh stores it);
            # anything else, such as a Markdown heading "第1章 Results", is a stored path as written.
            q = arabic_articles(p)
            lp = _legal_path(q) if RE_LEGAL.match(q) else None
            d = None if lp else RE_DECIMAL.fullmatch(p)
            if d and "." in d.group(1):
                lp = [d.group(1), *RE_PART.findall(d.group(2))]
            path += lp or ([p] if p else [])
        return Citation(work=m.group("work"), version_date=date, path=path, strict=True)

    t = re.search(r"《([^》]+)》\s*(.*)$", s)
    if t:
        title, rest = t.group(1).strip(), t.group(2).replace(" ", "")
        if not rest:
            return Citation(title=title)
        rest = arabic_articles(rest)
        m = RE_LEGAL.match(rest)
        if m:
            return Citation(title=title, path=_legal_path(rest) or [])
        d = RE_DECIMAL.fullmatch(rest)
        if d:
            return Citation(title=title, path=[d.group(1), *RE_PART.findall(d.group(2))])
        return None

    # KEY 5.3.2, KEY 第十八条, or a bare title followed by a legal reference (某某法第十八条).
    head, _, tail = s.partition(" ")
    if tail:
        tail = arabic_articles(tail.replace(" ", ""))
        if RE_LEGAL.match(tail):
            return Citation(work=head, path=_legal_path(tail) or [])
        d = RE_DECIMAL.fullmatch(tail)
        if d and "." in d.group(1):
            return Citation(work=head, path=[d.group(1), *RE_PART.findall(d.group(2))])
        return None
    s2 = arabic_articles(s)
    m2 = RE_LEGAL.search(s2)
    if m2 and m2.start() > 0:
        return Citation(title=s2[: m2.start()], path=_legal_path(s2) or [])
    return None
