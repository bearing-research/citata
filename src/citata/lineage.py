"""Which provision of one version of a work is which provision of another, when an amendment renumbers.

Paths are matched first, but an amendment that inserts or deletes an article renumbers every article after it:
the old 第十条 is now 第十一条, and the new 第十条 is another article. So provisions are paired by their wording
(the body without its label, `Segment.wording`), in this order:

1. Same path, same wording: unchanged.
2. Same wording under another path, where that wording occurs once in each version: moved, wording unchanged.
   Only these and (1) are the same article for links (`kb_related`); the database query there applies the same
   two rules (`TWINS_SQL`).
3. What is left, by similar but not equal text (the share of character pairs two wordings have in common, at
   least `SIMILAR`): first under the same path (changed in place), then across paths, most similar first (moved
   and reworded). Wording that occurs more than once in
   a version is not paired by (2) or (3): which copy is which cannot be told.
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
        """The change list kb_versions reports."""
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


def wording(row: dict) -> str:
    """The row's body without the number it opens with, so 第九条 against 第十一条 does not count as a difference."""
    body, number = row["body"], row.get("number")
    return body[len(number) :] if number and body.startswith(number) else body


def _score(g: Counter, size: int, h: Counter, other: int) -> float:
    inter = sum((g & h).values())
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

    for r in old:  # same number, similar text: no need to look further (and most amendments end here)
        q = new_by.get(r["path"])
        if r["path"] in pairs or q is None or q["path"] in taken or not (single(r) and single(q)):
            continue
        g, h = _grams(wording(r)), _grams(wording(q))
        if _score(g, sum(g.values()), h, sum(h.values())) >= similar:
            pair(r["path"], r["path"], True, 3)
    rest_old = [r for r in old if r["path"] not in pairs and single(r)]
    rest_new = [r for r in new if r["path"] not in taken and single(r)]
    grams_new = [(r, g, sum(g.values())) for r in rest_new for g in (_grams(wording(r)),)]
    scored = []
    for i, r in enumerate(rest_old):
        g = _grams(wording(r))
        size = sum(g.values())
        for j, (q, h, other) in enumerate(grams_new):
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
