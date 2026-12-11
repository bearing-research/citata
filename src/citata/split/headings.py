"""Plain headings, for documents with no numbering of their own: Markdown, or HTML and PDF converted to Markdown
by `citata convert --headings` (papers, guides).

A provision is a heading with the text under it, down to the next heading of any level. Its path is the chain of
heading titles from the top (`Methods/Sample`), so it survives sections being inserted before it; a title that
repeats under the same parent gets `~2`, `~3`. Text before the first heading is front matter.

Checks: a heading is never more than one level deeper than the one above it; every heading has a title.
"""

from __future__ import annotations

import re

from citata.split import Segment, lines_with_ends

RE_ATX = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
RE_FENCE = re.compile(r"^[ \t]*(```|~~~)")


def _clean(title: str) -> str:
    title = re.sub(r"[@#/]", " ", title)
    return re.sub(r"\s+", " ", title).strip()


class HeadingsProfile:
    name = "headings"

    def segments(self, text: str) -> list[Segment]:
        lines = lines_with_ends(text)
        segs: list[Segment] = []
        stack: list[tuple[int, str]] = []  # (level, path component)
        used: dict[tuple[str, ...], int] = {}
        fenced = False
        for ln in lines:
            if RE_FENCE.match(ln):
                fenced = not fenced
            m = None if fenced else RE_ATX.match(ln.rstrip("\n"))
            if m:
                level, title = len(m.group(1)), _clean(m.group(2))
                while stack and stack[-1][0] >= level:
                    stack.pop()
                parent = tuple(c for _, c in stack)
                key = (*parent, title)
                used[key] = used.get(key, 0) + 1
                comp = title if used[key] == 1 else f"{title}~{used[key]}"
                hp = " / ".join(parent)
                stack.append((level, comp))
                segs.append(
                    Segment(
                        "provision",
                        ln,
                        path="/".join((*parent, comp)),
                        number=None,
                        heading_path=hp,
                        attrs={"level": level, "title": title},
                        label=m.group(1),  # the # marks only: the title is wording, so a retitled section is reworded
                    )
                )
            elif segs:
                segs[-1].raw += ln
            else:
                segs.append(Segment("front", ln))
        return segs

    def check(self, text: str, segments: list[Segment]) -> list[str]:
        problems, prev = [], 0
        for s in segments:
            if s.kind != "provision":
                continue
            level = s.attrs["level"]
            if level > prev + 1:
                problems.append(f"heading {s.path!r} jumps from level {prev} to {level}")
            if not s.attrs["title"]:
                problems.append(f"a level {level} heading has no title")
            prev = level
        return problems

    def pinpoint(self, body: str, parts: list[str]) -> str | None:
        return None
