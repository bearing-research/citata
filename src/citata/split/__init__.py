"""Splitter profiles: cut one version's text into provisions, and check the cut before it can be loaded.

A profile returns segments that cover the source text exactly, in order. Some segments are provisions (the
addressable units that are stored, searched and cited); the rest are headings and front matter, which are not
stored as provisions but feed the heading path. Every profile's result goes through the same general checks
(the pieces rejoin to the source, paths are unique and valid, no provision is empty) plus the profile's own.

A file that fails any check is not loaded; it goes to a person.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class Segment:
    kind: str  # 'provision', 'heading' or 'front'
    raw: str  # exactly as in the source, whitespace and line ends included
    path: str = ""  # provisions only: stable within the work, unique in the version
    number: str | None = None
    heading_path: str = ""  # titles of the headings above it, joined with ' / '
    attrs: dict = field(default_factory=dict)
    label: str | None = None  # provisions only: the number or heading the body opens with (第1条, 3.1.2, ##)

    @property
    def body(self) -> str:
        return self.raw.strip()

    @property
    def body_hash(self) -> str:
        return hashlib.sha256(self.body.encode()).hexdigest()

    @property
    def wording(self) -> str:
        """The body without the label it opens with, so an article that is renumbered (第十条 becomes 第十一条) or
        relabelled (第1条 becomes 第一条) keeps the same wording. The whole body if no label is set or nothing
        else is left."""
        body = self.body
        if self.label and body.startswith(self.label):
            rest = body[len(self.label) :].strip()
            if rest:
                return rest
        return body

    @property
    def wording_hash(self) -> str:
        return hashlib.sha256(self.wording.encode()).hexdigest()


@dataclass
class SplitResult:
    profile: str
    segments: list[Segment]
    problems: list[str]  # empty means the file passed every check
    warnings: list[str] = field(default_factory=list)  # set by a load: what will not work well, not a refusal

    @property
    def provisions(self) -> list[Segment]:
        return [s for s in self.segments if s.kind == "provision"]

    @property
    def ok(self) -> bool:
        return not self.problems


class Profile(Protocol):
    name: str

    def segments(self, text: str) -> list[Segment]: ...

    def check(self, text: str, segments: list[Segment]) -> list[str]: ...

    def pinpoint(self, body: str, parts: list[str]) -> str | None:
        """The part of a provision's body named by sub-references (第二款, 第三项); None if not found."""
        ...


def normalise_newlines(text: str) -> str:
    """The splitters work on text with \\n line ends and no byte-order mark. The loader stores the original
    file untouched; this normalised text is what the checks compare against."""
    return text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")


def general_checks(text: str, segments: list[Segment]) -> list[str]:
    problems = []
    joined = "".join(s.raw for s in segments)
    if joined != text:
        at = next(
            (i for i, (a, b) in enumerate(zip(joined, text, strict=False)) if a != b), min(len(joined), len(text))
        )
        problems.append(f"the pieces do not rejoin to the source (first difference at character {at})")
    seen: set[str] = set()
    for s in segments:
        if s.kind != "provision":
            continue
        if not s.path or "@" in s.path or "#" in s.path:
            problems.append(f"invalid path {s.path!r}")
        if s.path in seen:
            problems.append(f"path {s.path} occurs twice")
        seen.add(s.path)
        if not s.body:
            problems.append(f"provision {s.path} is empty")
    if not any(s.kind == "provision" for s in segments):
        problems.append("no provisions found")
    return problems


class UnknownProfile(KeyError):
    """No splitter profile has this name."""


def get_profile(name: str) -> Profile:
    from citata.split.clauses_zh import ClausesZhProfile
    from citata.split.decimal import DecimalProfile
    from citata.split.headings import HeadingsProfile
    from citata.split.legal_zh import LegalZhProfile
    from citata.split.sections import SectionsProfile

    profiles: dict[str, Profile] = {
        p.name: p
        for p in (LegalZhProfile(), ClausesZhProfile(), DecimalProfile(), HeadingsProfile(), SectionsProfile())
    }
    if name not in profiles:
        raise UnknownProfile(f"unknown splitter profile {name!r}; known: {', '.join(sorted(profiles))}")
    return profiles[name]


def split(text: str, profile: str) -> SplitResult:
    p = get_profile(profile)
    text = normalise_newlines(text)
    segs = p.segments(text)
    return SplitResult(profile, segs, general_checks(text, segs) + p.check(text, segs))


def lines_with_ends(text: str) -> list[str]:
    return text.splitlines(keepends=True)
