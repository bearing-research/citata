"""Loading: corpora, versions, confirmation, relations and synonyms. Run by a librarian from the command line.

A version is loaded only if its file passes every check of its corpus's splitter profile; otherwise nothing is
written and the problems are reported, for a person to look at. Loading stores the original file in the object
store, inserts the version unconfirmed with its provisions, and indexes them. Confirmation is a separate step.

The file is stored last, inside the transaction: if storing fails nothing is written, and a version row never
names a file the store lacks. Only a failure at commit, after the file is stored, leaves an object no version
refers to; `citata verify` lists those.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from citata import objstore
from citata.cite import parse
from citata.search import index_version, known_tokenizers, phrase_limit
from citata.split import SplitResult, get_profile, split

MEDIA_TYPES = {".txt": "text/plain", ".md": "text/markdown", ".markdown": "text/markdown"}
TEXT_SUFFIXES = tuple(MEDIA_TYPES)


class LoadRefused(Exception):
    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = problems or []


def add_corpus(
    conn,
    key: str,
    title: str,
    language: str,
    tokenizer: str,
    profile: str,
    read_rule: str = "all",
    needs_confirmation: bool = True,
    has_effective_dates: bool = True,
) -> None:
    try:
        get_profile(profile)
    except KeyError as e:
        raise LoadRefused(e.args[0]) from None
    known = known_tokenizers(conn.cursor())
    if tokenizer not in known:
        raise LoadRefused(
            f"tokenizer {tokenizer!r} is not available in this database (known: {', '.join(known)}; "
            "pdb:* needs src/citata/schema/pg_search.sql and the pg_search extension)"
        )
    conn.execute(
        """INSERT INTO kb.corpus (corpus_key, title, language, tokenizer, splitter_profile, read_rule,
                                  needs_confirmation, has_effective_dates)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (key, title, language, tokenizer, profile, read_rule, needs_confirmation, has_effective_dates),
    )
    conn.commit()


def read_text(path: Path) -> tuple[bytes, str]:
    if path.suffix.lower() not in TEXT_SUFFIXES:
        raise LoadRefused(
            f"{path.name}: only text and Markdown files can be loaded so far "
            f"({', '.join(TEXT_SUFFIXES)}); convert Word, HTML and PDF first"
        )
    data = path.read_bytes()
    try:
        return data, data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise LoadRefused(f"{path.name} is not UTF-8") from e


def _corpus(conn, corpus: str) -> dict:
    row = conn.execute("SELECT * FROM kb.corpus WHERE corpus_key = %s", (corpus,)).fetchone()
    if row is None:
        raise LoadRefused(f"no corpus {corpus!r}")
    return row


def check_file(conn, corpus: str, path: Path) -> SplitResult:
    return split(read_text(path)[1], _corpus(conn, corpus)["splitter_profile"])


def load_version(
    conn,
    corpus: str,
    cite_key: str,
    title: str,
    path: Path,
    version_date: dt.date,
    *,
    effective_from: dt.date | None = None,
    promulgated_on: dt.date | None = None,
    source_url: str | None = None,
    retrieved_at: dt.datetime | None = None,
    issuer: str | None = None,
    doc_type: str | None = None,
    doc_number: str | None = None,
    attrs: dict | None = None,
) -> tuple[int, SplitResult]:
    # One read: the bytes that are hashed and stored are the bytes that are split.
    data, text = read_text(path)
    c = _corpus(conn, corpus)
    result = split(text, c["splitter_profile"])
    if not result.ok:
        raise LoadRefused(f"{path.name} failed the checks of profile {result.profile}", result.problems)

    with conn.transaction():
        work = conn.execute("SELECT work_id, corpus_key FROM kb.work WHERE cite_key = %s", (cite_key,)).fetchone()
        if work is None:
            work = conn.execute(
                """INSERT INTO kb.work (corpus_key, cite_key, title, issuer, doc_type, doc_number, attrs)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING work_id, corpus_key""",
                (corpus, cite_key, title, issuer, doc_type, doc_number, _json(attrs or {})),
            ).fetchone()
        elif work["corpus_key"] != corpus:
            raise LoadRefused(f"work {cite_key} belongs to corpus {work['corpus_key']}, not {corpus}")
        # The version this one replaces is the latest earlier one that is live, never a draft left unconfirmed.
        prev = conn.execute(
            """SELECT version_id FROM kb.v_version_live WHERE work_id = %s AND version_date < %s
               ORDER BY version_date DESC LIMIT 1""",
            (work["work_id"], version_date),
        ).fetchone()
        v = conn.execute(
            """INSERT INTO kb.version (work_id, version_date, promulgated_on, effective_from, replaces_version_id,
                                       source_url, source_hash, source_type, retrieved_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING version_id""",
            (
                work["work_id"],
                version_date,
                promulgated_on,
                effective_from,
                prev["version_id"] if prev else None,
                source_url,
                objstore.hash_of(data),
                MEDIA_TYPES[path.suffix.lower()],
                retrieved_at or dt.datetime.now(dt.UTC),
            ),
        ).fetchone()
        for i, s in enumerate(result.provisions, 1):
            conn.execute(
                """INSERT INTO kb.provision
                       (version_id, path, ordinal, heading_path, number, body, body_hash, wording_hash, attrs)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    v["version_id"],
                    s.path,
                    i,
                    s.heading_path,
                    s.number,
                    s.body,
                    s.body_hash,
                    s.wording_hash,
                    _json(s.attrs),
                ),
            )
        index_version(conn.cursor(), v["version_id"])
        for s in result.provisions:
            why = phrase_limit(c["tokenizer"], s.heading_path, s.body)
            if why:
                result.warnings.append(f"{s.path}: search will miss some phrases: {why}")
        h = objstore.hash_of(data)
        # Held until commit: `verify --remove-orphans` will not delete this file while the load is open.
        conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (objstore.lock_key(h),))
        objstore.put(data)
    return v["version_id"], result


def _version(conn, cite_key: str, version_date: dt.date) -> dict:
    row = conn.execute(
        """SELECT v.* FROM kb.version v JOIN kb.work w USING (work_id)
            WHERE w.cite_key = %s AND v.version_date = %s""",
        (cite_key, version_date),
    ).fetchone()
    if row is None:
        raise LoadRefused(f"no version {cite_key}@{version_date}")
    return row


def confirm(conn, cite_key: str, version_date: dt.date, by: str, effective_from: dt.date | None = None) -> None:
    """Confirm a version. Every earlier confirmed version of the work that has no end yet ends (amended) on the day
    this one takes effect, in the same transaction, whichever versions were loaded in between and left
    unconfirmed."""
    with conn.transaction():
        v = _version(conn, cite_key, version_date)
        start = effective_from or v["effective_from"]
        if effective_from and v["effective_from"] != effective_from:
            conn.execute(
                "UPDATE kb.version SET effective_from = %s WHERE version_id = %s", (effective_from, v["version_id"])
            )
        if start:
            conn.execute(
                """UPDATE kb.version SET effective_to = %(s)s, end_reason = 'amended'
                    WHERE work_id = %(w)s AND version_date < %(d)s AND confirmed_at IS NOT NULL
                      AND effective_to IS NULL AND (effective_from IS NULL OR effective_from < %(s)s)""",
                {"s": start, "w": v["work_id"], "d": v["version_date"]},
            )
        conn.execute(
            "UPDATE kb.version SET confirmed_by = %s, confirmed_at = now() WHERE version_id = %s", (by, v["version_id"])
        )


def end_version(conn, cite_key: str, version_date: dt.date, effective_to: dt.date, reason: str) -> None:
    with conn.transaction():
        v = _version(conn, cite_key, version_date)
        conn.execute(
            "UPDATE kb.version SET effective_to = %s, end_reason = %s WHERE version_id = %s",
            (effective_to, reason, v["version_id"]),
        )


def _endpoint(conn, ref: str) -> tuple[int | None, int | None]:
    """A strict reference for a relation: KEY (a work) or KEY@DATE#PATH (one provision), the path in any form the
    citation parser accepts (第18条 is 第十八条)."""
    if "#" not in ref:
        w = conn.execute("SELECT work_id FROM kb.work WHERE cite_key = %s", (ref,)).fetchone()
        if w is None:
            raise LoadRefused(f"no work {ref}")
        return w["work_id"], None
    c = parse(ref)
    if c is None or not c.strict or not c.work or not c.path:
        raise LoadRefused(f"{ref}: not a citation (KEY@DATE#PATH, the date as YYYY-MM-DD)")
    if c.version_date is None:
        raise LoadRefused(f"{ref}: a provision in a relation needs its version date (KEY@DATE#PATH)")
    key, version_date, path = c.work, c.version_date, "/".join(c.path)
    v = _version(conn, key, version_date)
    p = conn.execute(
        "SELECT provision_id FROM kb.provision WHERE version_id = %s AND path = %s", (v["version_id"], path)
    ).fetchone()
    if p is None:
        raise LoadRefused(f"no provision {ref}")
    return None, p["provision_id"]


def add_relation(conn, kind: str, source: str, target: str) -> None:
    fw, fp = _endpoint(conn, source)
    tw, tp = _endpoint(conn, target)
    conn.execute(
        """INSERT INTO kb.relation (kind, from_work_id, from_provision_id, to_work_id, to_provision_id)
           VALUES (%s, %s, %s, %s, %s)""",
        (kind, fw, fp, tw, tp),
    )
    conn.commit()


def add_synonym(conn, corpus: str, term: str, equivalent: str, by: str) -> None:
    conn.execute(
        "INSERT INTO kb.synonym (corpus_key, term, equivalent, added_by) VALUES (%s, %s, %s, %s)",
        (corpus, term, equivalent, by),
    )
    conn.commit()


def reindex(conn, corpus: str | None = None) -> int:
    n = 0
    with conn.transaction():
        rows = conn.execute(
            """SELECT v.version_id FROM kb.version v JOIN kb.work w USING (work_id)
                WHERE %(c)s::text IS NULL OR w.corpus_key = %(c)s""",
            {"c": corpus},
        ).fetchall()
        for r in rows:
            n += index_version(conn.cursor(), r["version_id"])
    return n


def _json(d: dict):
    from psycopg.types.json import Jsonb

    return Jsonb(d)
