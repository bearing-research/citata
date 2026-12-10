"""Which provision of one version of a work is which provision of another, when an amendment renumbers.

Paths are matched first, but an amendment that inserts or deletes an article renumbers every article after it:
the old 第十条 is now 第十一条, and the new 第十条 is another article. So provisions are paired by their wording
(the body without its label, `Segment.wording`), in this order:

1. Same path, same wording: unchanged.
2. Same wording under another path, where that wording occurs once in each version: moved, wording unchanged.
   Only these and (1) are the same article for links (`kb_related`); the database query there applies the same
   two rules (`TWINS_SQL`).
3. What is left, by similar but not equal text (the share of character pairs two bodies have in common, at least
   `SIMILAR`), most similar first: changed, under the same path or moved. Wording that occurs more than once in
   a version is not paired by (2) or (3): which copy is which cannot be told.
4. What is still left under the same path in both, where the numbering has not shifted (the nearest article
   before it that is paired, or failing that after it, kept its number): changed, rewritten beyond recognition
   in its place. Where the numbering has shifted, the same number is another article.
5. The rest: removed from the old version, added in the new.

Step 3 is a heuristic. It has been tried on the texts written for the tests and on the amended laws listed in
the notes for agents; it can pair two different articles that share boilerplate (penalty clauses, say) when both
were amended.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

SIMILAR = 0.5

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


def match(old: list[dict], new: list[dict], similar: float = SIMILAR) -> Matching:
    """Pair two versions' provisions. Each row has path, wording_hash and body, in reading order."""
    old_by, new_by = {r["path"]: r for r in old}, {r["path"]: r for r in new}
    pairs: dict[str, Pair] = {}  # by old path
    taken: set[str] = set()  # new paths already paired

    def pair(o: str, n: str, changed: bool) -> None:
        pairs[o] = Pair(o, n, changed)
        taken.add(n)

    for path, r in old_by.items():  # 1
        q = new_by.get(path)
        if q is not None and q["wording_hash"] == r["wording_hash"]:
            pair(path, path, False)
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
            pair(r["path"], n, False)

    rest_old = [r for r in old if r["path"] not in pairs]
    rest_new = [r for r in new if r["path"] not in taken]
    grams_new = [(r, _grams(r["body"])) for r in rest_new]
    scored = []
    for i, r in enumerate(rest_old):  # 3
        g = _grams(r["body"])
        size = sum(g.values())
        for j, (q, h) in enumerate(grams_new):
            if q["wording_hash"] == r["wording_hash"]:  # the same words more than once: which is which is unknown
                continue
            other = sum(h.values())
            if min(size, other) / max(size, other) < similar:  # too different in length to reach the bar
                continue
            inter = sum((g & h).values())
            score = inter / (size + other - inter)
            if score >= similar:
                scored.append((-score, r["path"] != q["path"], i, j, r["path"], q["path"]))
    for _, _, _, _, o, n in sorted(scored):
        if o not in pairs and n not in taken:
            pair(o, n, True)
    paths = [r["path"] for r in old]
    for k, o in enumerate(paths):  # 4
        if o in pairs or o not in new_by or o in taken:
            continue
        near = next((pairs[x] for x in reversed(paths[:k]) if x in pairs), None)
        near = near or next((pairs[x] for x in paths[k + 1 :] if x in pairs), None)
        if near is None or near.old == near.new:
            pair(o, o, True)

    order = {r["path"]: i for i, r in enumerate(old)}
    return Matching(
        pairs=sorted(pairs.values(), key=lambda p: order[p.old]),
        removed=[r["path"] for r in old if r["path"] not in pairs],
        added=[r["path"] for r in new if r["path"] not in taken],
    )
