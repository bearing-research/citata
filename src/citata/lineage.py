"""Which provision of one version of a work is which provision of another, when an amendment renumbers.

Paths are matched first, but an amendment that inserts or deletes an article renumbers every article after it:
the old 第十条 is now 第十一条, and the new 第十条 is another article. So provisions are paired by their wording
(the body without its label, `Segment.wording`), in this order:

1. Same path, same wording: unchanged.
2. Same wording under another path, where that wording occurs once in each version: moved, wording unchanged.
   Only these and (1) are the same article for links (`list_related`); the database query there applies the same
   two rules (`TWINS_SQL`).
3. What is left, by similar but not equal text (the share of character pairs two wordings have in common, at
   least `SIMILAR`), most similar first, the same path winning a tie: changed in place where the path is the
   same, moved and reworded where it is not. Wording that occurs more than once in a version is not paired by
   (2) or (3): which copy is which cannot be told.
4. What is still left under the same path in both, where the numbering has not shifted around it (the nearest
   paired article before it and the nearest after it kept their numbers): changed, rewritten beyond recognition
   in its place. Where the numbering shifts after it but held before it, the two must still share a quarter of
   their character pairs (`RELATED`); otherwise the same number is another article.
5. The rest: removed from the old version, added in the new.

Step 3 is a heuristic. It has been tried on the texts written for the tests and on the amended laws listed in
the notes for agents; it can pair two different articles that share boilerplate (penalty clauses, say) when both
were amended.
"""

from __future__ import annotations

import bisect
import re
from collections import Counter
from dataclasses import dataclass, field

SIMILAR = 0.5
RELATED = 0.25  # step 4, where the numbering shifts after an article: the least it shares with its successor

# Provisions of other versions of the same work that are the same article as %(pid)s with unchanged wording:
# steps 1 and 2 above. Parameters: work (work_id), pid, version (its version_id), path, wording (its hash).
TWINS_SQL = """
    SELECT q.provision_id, q.path, v.version_date, v.cite_key FROM kb.provision q
      JOIN kb.v_version_live v USING (version_id)
     WHERE v.work_id = %(work)s AND q.wording_hash = %(wording)s
       AND (q.path = %(path)s
            OR (NOT EXISTS (SELECT 1 FROM kb.provision x WHERE x.version_id = q.version_id
                               AND x.wording_hash = %(wording)s AND x.provision_id <> q.provision_id)
                AND NOT EXISTS (SELECT 1 FROM kb.provision x WHERE x.version_id = %(version)s
                                   AND x.wording_hash = %(wording)s AND x.provision_id <> %(pid)s)))
"""


@dataclass(frozen=True)
class Pair:
    old: str
    new: str
    wording_changed: bool
    step: int = field(default=0, compare=False)  # which step of the module docstring paired them (1-4)


@dataclass
class Matching:
    pairs: list[Pair]
    removed: list[str]  # paths in the old version, reading order
    added: list[str]  # paths in the new version, reading order

    def new_of(self, old_path: str) -> Pair | None:
        return next((p for p in self.pairs if p.old == old_path), None)

    def changes(self) -> dict:
        """The change list list_versions reports."""
        return {
            "added": self.added,
            "removed": self.removed,
            "changed": [p.new for p in self.pairs if p.old == p.new and p.wording_changed],
            "moved": [
                {"from": p.old, "to": p.new, "text_changed": p.wording_changed} for p in self.pairs if p.old != p.new
            ],
        }


def _grams(body: str) -> Counter:
    """Character pairs, white space left out. Similarity is the share two bodies have in common (multiset
    Jaccard index)."""
    s = re.sub(r"\s+", "", body)
    return Counter(s[i : i + 2] for i in range(len(s) - 1)) if len(s) > 1 else Counter([s])


_HEADING_MARKS = re.compile(r"#+[ \t]+")


def wording(row: dict) -> str:
    """The row's body without the label it opens with, as `Segment.wording` hashes it: its number (so 第九条 against
    第十一条 does not count as a difference) or a Markdown heading's # marks (so ## against ### does not either)."""
    body, number = row["body"], row.get("number")
    if number and body.startswith(number):
        rest = body[len(number) :].strip()
    elif m := _HEADING_MARKS.match(body):
        rest = body[m.end() :].strip()
    else:
        return body
    return rest or body


def _score(g: Counter, size: int, h: Counter, other: int) -> float:
    # The keys in common are found in C; most pairs of articles share few, so little is left to add up.
    inter = sum(min(g[k], h[k]) for k in g.keys() & h.keys())
    return inter / (size + other - inter) if size + other > inter else 1.0


def similarity(old: dict, new: dict) -> float:
    """The share of character pairs two provisions' wordings have in common (0 to 1), as the pairing uses it.
    Each row has body and number."""
    g, h = _grams(wording(old)), _grams(wording(new))
    return _score(g, sum(g.values()), h, sum(h.values()))


def match(old: list[dict], new: list[dict], similar: float = SIMILAR) -> Matching:
    """Pair two versions' provisions. Each row has path, wording_hash, body and number, in reading order."""
    old_by, new_by = {r["path"]: r for r in old}, {r["path"]: r for r in new}
    pairs: dict[str, Pair] = {}  # by old path
    taken: set[str] = set()  # new paths already paired

    def pair(o: str, n: str, changed: bool, step: int) -> None:
        pairs[o] = Pair(o, n, changed, step)
        taken.add(n)

    for path, r in old_by.items():  # 1
        q = new_by.get(path)
        if q is not None and q["wording_hash"] == r["wording_hash"]:
            pair(path, path, False, 1)
    old_count = Counter(r["wording_hash"] for r in old)
    new_at = {}
    for r in new:
        new_at.setdefault(r["wording_hash"], []).append(r["path"])
    for r in old:  # 2
        h = r["wording_hash"]
        if r["path"] in pairs or old_count[h] != 1 or len(new_at.get(h, ())) != 1:
            continue
        n = new_at[h][0]
        if n not in taken:
            pair(r["path"], n, False, 2)

    # 3: wording that is repeated in its own version is left out, which copy is which cannot be told
    def single(r: dict) -> bool:
        return old_count[r["wording_hash"]] <= 1 and len(new_at.get(r["wording_hash"], ())) <= 1

    # Every remaining old article against every remaining new one, most similar first; at equal similarity the
    # same number wins. The same number is not tried first: after a renumbering, a neighbour that shares
    # boilerplate can pass the bar under the old number while the article itself sits one number on.
    rest_old = [
        (r, g, sum(g.values())) for r in old if r["path"] not in pairs and single(r) for g in (_grams(wording(r)),)
    ]
    rest_new = [
        (r, g, sum(g.values())) for r in new if r["path"] not in taken and single(r) for g in (_grams(wording(r)),)
    ]

    # First, without scoring every article against every other (which takes minutes for a long law reworded
    # throughout): an article under its old number is paired at once where nothing else can be more similar to
    # either side. Similarity is at most the ratio of the two lengths, so only articles close enough in length
    # are scored. The pairs made here are exactly those the ordering below would make first.
    by_size_old = sorted(((size, i) for i, (_, _, size) in enumerate(rest_old)))
    by_size_new = sorted(((size, j) for j, (_, _, size) in enumerate(rest_new)))
    at_new = {r["path"]: j for j, (r, _, _) in enumerate(rest_new)}

    def rival(pool, by_size, skip: int, g: Counter, size: int, score: float) -> bool:
        """Is anything in the pool, other than `skip`, more similar to this wording than `score`?"""
        lo = bisect.bisect_right(by_size, (size * score, len(pool)))
        for other, k in by_size[lo:]:
            if other * score >= size:
                break
            if k != skip and _score(g, size, pool[k][1], other) > score:
                return True
        return False

    for i, (r, g, size) in enumerate(rest_old):
        j = at_new.get(r["path"])
        if j is None:
            continue
        _, h, other = rest_new[j]
        score = _score(g, size, h, other)
        if score < similar or rival(rest_new, by_size_new, j, g, size, score):
            continue
        if not rival(rest_old, by_size_old, i, h, other, score):
            pair(r["path"], r["path"], True, 3)

    rest_old = [x for x in rest_old if x[0]["path"] not in pairs]
    rest_new = [x for x in rest_new if x[0]["path"] not in taken]
    scored = []
    for i, (r, g, size) in enumerate(rest_old):
        for j, (q, h, other) in enumerate(rest_new):
            if min(size, other) / max(size, other) < similar:  # too different in length to reach the bar
                continue
            score = _score(g, size, h, other)
            if score >= similar:
                scored.append((-score, r["path"] != q["path"], i, j, r["path"], q["path"]))
    for _, _, _, _, o, n in sorted(scored):
        if o not in pairs and n not in taken:
            pair(o, n, True, 3)

    paths = [r["path"] for r in old]
    for k, o in enumerate(paths):  # 4
        if o in pairs or o not in new_by or o in taken:
            continue
        before = next((pairs[x] for x in reversed(paths[:k]) if x in pairs), None)
        after = next((pairs[x] for x in paths[k + 1 :] if x in pairs), None)
        if any(p is not None and p.old != p.new for p in (before, after)):
            # The numbering has shifted on one side: the same number is the same article only if the numbering
            # before it held and the two still share some text.
            if before is None or before.old != before.new:
                continue
            g, h = _grams(wording(old_by[o])), _grams(wording(new_by[o]))
            if _score(g, sum(g.values()), h, sum(h.values())) < RELATED:
                continue
        pair(o, o, True, 4)

    order = {r["path"]: i for i, r in enumerate(old)}
    return Matching(
        pairs=sorted(pairs.values(), key=lambda p: order[p.old]),
        removed=[r["path"] for r in old if r["path"] not in pairs],
        added=[r["path"] for r in new if r["path"] not in taken],
    )
