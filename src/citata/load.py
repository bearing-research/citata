"""Loading: corpora, versions, confirmation, relations and synonyms. Run by a librarian from the command line.

A version is loaded only if its file passes every check of its corpus's splitter profile; otherwise nothing is
written and the problems are reported, for a person to look at. Loading stores the original file in the object
store, inserts the version unconfirmed with its provisions, and indexes them. Confirmation is a separate step.

The file is stored last, inside the transaction: if storing fails nothing is written, and a version row never
names a file the store lacks. Only a failure at commit, after the file is stored, leaves an object no version
refers to; `citata verify` lists those.

With an ingestion ledger (`citata.provenance`), where the text came from is recorded there first: the original as
fetched or supplied, the text converted from it, a hand edit, or the script and inputs that built it. The version
names the loaded text's ledger record (`ledger_ref`), and that record is pinned once the load commits.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import psycopg
from vestigo.store import ArtifactStore

from citata import objstore, provenance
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
            "bm25:* needs src/citata/schema/bm25.sql and the pg_textsearch extension, "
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
    by: str | None = None,
    origin: provenance.Origin | None = None,
    ledger: ArtifactStore | None = None,
) -> tuple[int, SplitResult]:
    """Load a file as a version of the work, made on its first load. The title and number are kept with the version,
    as it gives them; issuer, doc_type and attrs are the work's, and count on its first load only. `by` is who loads
    it (default: the database login). With a `ledger`, how the text was made (`origin`; without one, that a person
    supplied it) is recorded there before the load, and pinned after it; where its one original was fetched with
    `citata fetch`, the fetch gives source_url and retrieved_at unless they are given. An origin needs a ledger."""
    # One read: the bytes that are hashed and stored are the bytes that are split.
    data, text = read_text(path)
    c = _corpus(conn, corpus)
    result = split(text, c["splitter_profile"])
    if not result.ok:
        raise LoadRefused(f"{path.name} failed the checks of profile {result.profile}", result.problems)

    if origin is not None and ledger is None:
        raise provenance.LedgerError(
            f"recording where a text came from needs the ingestion ledger ({provenance.LEDGER_ENV})"
        )
    who = by or conn.execute("SELECT current_user AS u").fetchone()["u"]
    h = objstore.hash_of(data)
    ledger_ref = None
    if ledger is not None:
        # The ledger first: an entry whose load then fails is a record of work done; a load never lacks its entry.
        rec = provenance.record_origin(ledger, origin, data, path.name, who)
        if rec.ref.sha256 != h:
            raise provenance.LedgerError(f"{rec.ref}: the ledger recorded other bytes than {path.name}")
        ledger_ref = str(rec.ref)
        result.warnings += rec.warnings
        source_url = source_url or rec.source_url
        retrieved_at = retrieved_at or rec.retrieved_at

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
            """INSERT INTO kb.version (work_id, version_date, title, doc_number, promulgated_on, effective_from, replaces_version_id,
                                       source_url, source_hash, source_type, retrieved_at, ledger_ref, loaded_by)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING version_id""",
            (
                work["work_id"],
                version_date,
                title,
                doc_number or None,
                promulgated_on,
                effective_from,
                prev["version_id"] if prev else None,
                source_url,
                h,
                MEDIA_TYPES[path.suffix.lower()],
                retrieved_at or dt.datetime.now(dt.UTC),
                ledger_ref,
                who,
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
            why = phrase_limit(c["tokenizer"], s.heading_path, s.body, c["language"])
            if why:
                result.warnings.append(f"{s.path}: search will miss some phrases: {why}")
        # Held until commit: `verify --remove-orphans` will not delete this file while the load is open.
        conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (objstore.lock_key(h),))
        objstore.put(data)
    if ledger is not None and ledger_ref is not None:
        # After the commit: the version is loaded whatever happens here, so a failure is a warning, not a refusal;
        # `citata verify --ledger --repin` makes a lost pin.
        try:
            provenance.pin(ledger, ledger_ref, provenance.holder(cite_key, version_date), who)
        except (provenance.LedgerError, psycopg.Error, OSError, ValueError) as e:  # ValueError: vestigo's refusals
            result.warnings.append(f"{ledger_ref}: not every step pinned ({e}): run `citata verify --ledger --repin`")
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


def confirm(
    conn,
    cite_key: str,
    version_date: dt.date,
    by: str,
    effective_from: dt.date | None = None,
    *,
    title: str | None = None,
    doc_number: str | None = None,
) -> None:
    """Confirm a version. Every earlier confirmed version of the work that has no end yet ends (amended) on the day
    this one takes effect, in the same transaction, whichever versions were loaded in between and left
    unconfirmed. A title or number given here replaces the one it was loaded with (an empty number removes it); both
    are fixed from then on."""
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
            """UPDATE kb.version SET confirmed_by = %s, confirmed_at = now(), title = %s, doc_number = %s
                WHERE version_id = %s""",
            (by, title or v["title"], v["doc_number"] if doc_number is None else doc_number or None, v["version_id"]),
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


def read_synonyms(text: str) -> list[tuple[str, str]]:
    """Pairs from a synonym list: one group of equivalent terms per line, separated by tabs; every term of a group is
    paired with every other. Blank lines and lines starting with # are skipped. Refused, with every bad line named,
    if a line has fewer than two terms."""
    pairs, problems = [], []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = [t.strip() for t in line.split("\t")]
        cut = next((i for i, t in enumerate(fields) if t.startswith("#")), len(fields))
        terms = list(dict.fromkeys(t for t in fields[:cut] if t))
        if len(terms) < 2:
            problems.append(f"line {n}: needs at least two different terms separated by tabs")
            continue
        pairs += [(a, b) for i, a in enumerate(terms) for b in terms[i + 1 :]]
    if problems:
        raise LoadRefused("the synonym list has lines that are not groups of terms", problems)
    return pairs


def add_synonyms(conn, corpus: str, pairs: list[tuple[str, str]], by: str) -> int:
    """Add pairs of equivalent search terms in one transaction; pairs already there (either way round) are skipped.
    Returns the number added."""
    n = 0
    with conn.transaction():
        for term, equivalent in pairs:
            r = conn.execute(
                """INSERT INTO kb.synonym (corpus_key, term, equivalent, added_by)
                   SELECT %(c)s, %(t)s, %(e)s, %(b)s
                    WHERE NOT EXISTS (SELECT 1 FROM kb.synonym WHERE corpus_key = %(c)s
                                         AND ((term, equivalent) = (%(t)s, %(e)s) OR (term, equivalent) = (%(e)s, %(t)s)))""",
                {"c": corpus, "t": term, "e": equivalent, "b": by},
            )
            n += r.rowcount
    return n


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


def read_names(text: str) -> list[tuple[str, str, str, str]]:
    """Rows of a provision-name list: tab-separated work (cite key), path, name, source, one name a line; a header
    line starting with `work` and lines starting with # are skipped. Refused, with every bad line named, if a line
    does not have four fields."""
    rows, problems = [], []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#") or line.split("\t")[0] == "work":
            continue
        f = [x.strip() for x in line.split("\t")]
        if len(f) != 4 or not all(f):
            problems.append(f"line {n}: needs four fields (work, path, name, source), separated by tabs")
            continue
        rows.append((f[0], f[1], f[2], f[3]))
    if problems:
        raise LoadRefused("the name list has bad lines", problems)
    return rows


def add_names(conn, rows: list[tuple[str, str, str, str]], by: str) -> int:
    """Add names for provisions (work cite key, path, name, source) in one transaction. Refused, nothing added, if
    a work does not exist or none of its versions has the path. A name already there for the provision is kept
    with its first source. Returns the number added."""
    problems = []
    n = 0
    with conn.transaction():
        for work, path, name, source in rows:
            w = conn.execute(
                """SELECT w.work_id, EXISTS (SELECT 1 FROM kb.provision p JOIN kb.version v USING (version_id)
                                              WHERE v.work_id = w.work_id AND p.path = %s) AS has_path
                     FROM kb.work w WHERE w.cite_key = %s""",
                (path, work),
            ).fetchone()
            if w is None:
                problems.append(f"no work {work!r}")
            elif not w["has_path"]:
                problems.append(f"{work} has no provision {path!r}")
            else:
                r = conn.execute(
                    """INSERT INTO kb.provision_name (work_id, path, name, source, added_by)
                       VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (w["work_id"], path, name, source, by),
                )
                n += r.rowcount
        if problems:
            raise LoadRefused("names for provisions that do not exist", list(dict.fromkeys(problems)))
    return n
