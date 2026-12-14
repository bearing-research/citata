"""Check the object store against the database: `citata verify`.

- missing: a version, a recorded file (kb.file: originals, converted texts, scripts) or an asset names a file the
  store does not have;
- damaged: a stored file's bytes no longer match the hash it is stored under;
- orphans: stored files no version, recorded file or asset names (left when a load failed at commit, after its file was stored);
- leftovers: temporary files from a writer that was killed mid-write.

Missing and damaged files are problems: a citation's source can no longer be shown. Orphans and leftovers are not;
they can be removed. An orphan is deleted only inside a transaction that holds its advisory lock exclusively and
has checked again that nothing names it: a load holds the same lock shared from just before it stores its file
until it commits, so a file a load is about to name is never deleted. A grace period (default one hour) also
spares recent files. The store must belong to this database alone.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field
from pathlib import Path

from citata import objstore

REFERENCES = """
SELECT v.source_hash AS hash, w.cite_key || '@' || v.version_date AS ref
  FROM kb.version v JOIN kb.work w USING (work_id)
UNION ALL
SELECT f.file_hash, 'file ' || coalesce(f.name, '') FROM kb.file f
 WHERE NOT EXISTS (SELECT 1 FROM kb.version v WHERE v.source_hash = f.file_hash)
UNION ALL
SELECT a.object_hash, w.cite_key || '@' || v.version_date || '#' || p.path || ' asset ' || a.ordinal
  FROM kb.asset a JOIN kb.provision p USING (provision_id) JOIN kb.version v USING (version_id)
  JOIN kb.work w USING (work_id)
 WHERE a.object_hash IS NOT NULL
"""


@dataclass
class Report:
    objects: int = 0
    references: int = 0
    missing: list[tuple[str, str]] = field(default_factory=list)  # (hash, what names it)
    damaged: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    leftovers: list[Path] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.damaged


UNNAMED = """SELECT NOT EXISTS (SELECT 1 FROM kb.version WHERE source_hash = %(h)s)
                  AND NOT EXISTS (SELECT 1 FROM kb.file WHERE file_hash = %(h)s)
                  AND NOT EXISTS (SELECT 1 FROM kb.asset WHERE object_hash = %(h)s) AS unnamed"""


def _remove_if_unnamed(conn, h: str) -> bool:
    """Delete an orphan, unless a load holds its lock or something has named it since the references were read."""
    with conn.transaction():
        got = conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS got", (objstore.lock_key(h),)).fetchone()
        if not (got and got["got"]):
            return False
        row = conn.execute(UNNAMED, {"h": h}).fetchone()
        if not (row and row["unnamed"]):
            return False
        objstore.remove(h)
        return True


def verify(conn, *, remove_orphans: bool = False, grace: dt.timedelta = dt.timedelta(hours=1)) -> Report:
    r = Report()
    named: dict[str, list[str]] = {}
    for row in conn.execute(REFERENCES):
        named.setdefault(row["hash"], []).append(row["ref"])
        r.references += 1

    cutoff = time.time() - grace.total_seconds()
    stored = set()
    for h, path in objstore.objects():
        r.objects += 1
        stored.add(h)
        if objstore.hash_of(path.read_bytes()) != h:
            r.damaged.append(h)
        elif h not in named:
            r.orphans.append(h)
            if remove_orphans and path.stat().st_mtime < cutoff and _remove_if_unnamed(conn, h):
                r.removed.append(h)

    for h, refs in named.items():
        if h not in stored:
            r.missing.extend((h, ref) for ref in refs)

    for path in objstore.leftovers():
        r.leftovers.append(path)
        if remove_orphans and path.stat().st_mtime < cutoff:
            path.unlink()
            r.removed.append(str(path))
    return r
