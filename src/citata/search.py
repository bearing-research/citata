"""Full-text search. A corpus's `tokenizer` names where its text is tokenised, and so which index serves it:

    pdb:<name>     ParadeDB pg_search (`src/citata/schema/pg_search.sql`, optional): BM25 inside the database.
                   Each name is a pair of indexed fields in that file: `pdb:jieba` is the unaliased heading_path and
                   body (Chinese), and any other `pdb:<name>` is the pair aliased `heading_<name>` and
                   `body_<name>` (shipped: `icu` for most languages, `english` with stemming and stop words). A new
                   language is a new pair there; no code change. Every word must match with all its tokens (`&&&`).
    pg:<config>    PostgreSQL's own text search (`src/citata/schema/search.sql`), with any installed configuration:
                   `pg:english`, `pg:french`, `pg:simple`, ... (stemming and stop words per language). Every word
                   must match as a phrase; ranked with ts_rank_cd, headings weighted up.
    cjk_bigram     The fallback for Chinese, Japanese and Korean without ParadeDB: tokens made in Python by
                   `citata.tokenize`, stored in the same tsvector index, ranked the same way.

All three apply the same filters (corpus, as_of, issuer, doc_type, work), widen each word with the corpus's synonyms,
and return (provision_id, rank). Only the version of each work in force on as_of is searched (`kb.versions_on`).
The tsvector index inherits PostgreSQL's limits (positions up to 16383, 256 per lexeme): in a provision past them
phrases are missed, and a load warns about every such provision (`phrase_limit`). ParadeDB has no such limits. BM25 and ts_rank_cd are on different scales; a search over corpora served by
different indexes interleaves them by rank anyway, which is a known weakness.

This module and the two schema files are the only places that know how search is stored. The pdb:jieba path is
tested in CI on ParadeDB 0.27.2 (PostgreSQL 18). How good any of them is has not been measured for any corpus.
"""

from __future__ import annotations

import re
from collections import Counter

from citata import tokenize
from citata.tokenize import (
    MAX_POSITION,
    MAX_POSITIONS_PER_LEXEME,
    limit_exceeded,
    query_words,
    tsquery_literal,
    tsvector_literal,
)

WEIGHTS = "{0.1, 0.2, 0.4, 1.0}"  # D, C, B, A
# How a query word is cut for pdb:jieba: whole words only, as ParadeDB advises for queries in search mode.
JIEBA_QUERY = "pdb.jieba('search_mode=false', 'chinese_convert=t2s')"


def backend(tokenizer: str) -> str:
    if tokenizer == tokenize.NAME:
        return "bigram"
    if tokenizer.startswith("pg:"):
        return "pg"
    if tokenizer.startswith("pdb:"):
        return "pdb"
    raise ValueError(f"unknown tokenizer {tokenizer!r}")


def known_tokenizers(cur) -> tuple[str, ...]:
    """Tokenizers a corpus may name in this database: cjk_bigram, pg:<each installed text search configuration>,
    and, where the ParadeDB index exists, pdb:<each field pair it has>."""
    cur.execute("SELECT cfgname FROM pg_ts_config ORDER BY cfgname")
    out = [tokenize.NAME, *(f"pg:{r['cfgname']}" for r in cur.fetchall())]
    cur.execute(
        """SELECT indexdef FROM pg_indexes WHERE schemaname = 'kb' AND tablename = 'search_text'
             AND indexdef ILIKE '%%using paradedb%%'"""
    )
    row = cur.fetchone()
    if row:
        defn = row["indexdef"]
        if re.search(r"body\)?::pdb\.jieba", defn) and "alias=body_jieba" not in defn:
            out.append("pdb:jieba")
        out += [f"pdb:{a}" for a in re.findall(r"alias=body_([A-Za-z0-9_]+)", defn)]
    return tuple(out)


def index_version(cur, version_id: int) -> int:
    """(Re)index every provision of one version for its corpus's tokenizer. Returns the number indexed."""
    cur.execute(
        """SELECT p.provision_id, p.heading_path, p.body, w.corpus_key, c.tokenizer
             FROM kb.provision p JOIN kb.version v USING (version_id) JOIN kb.work w USING (work_id)
             JOIN kb.corpus c USING (corpus_key) WHERE p.version_id = %s""",
        (version_id,),
    )
    rows = cur.fetchall()
    for r in rows:
        kind = backend(r["tokenizer"])
        if kind == "pdb":
            cur.execute(
                """INSERT INTO kb.search_text (provision_id, corpus_key, heading_path, body) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (provision_id) DO UPDATE SET corpus_key = EXCLUDED.corpus_key,
                       heading_path = EXCLUDED.heading_path, body = EXCLUDED.body, indexed_at = now()""",
                (r["provision_id"], r["corpus_key"], r["heading_path"], r["body"]),
            )
            continue
        if kind == "pg":
            tsv_sql = (
                "setweight(to_tsvector(%(cfg)s::regconfig, %(h)s), 'A') || "
                "setweight(to_tsvector(%(cfg)s::regconfig, %(b)s), 'D')"
            )
            params = {"cfg": r["tokenizer"][3:], "h": r["heading_path"], "b": r["body"]}
        else:
            tsv_sql = "%(tsv)s::tsvector"
            params = {"tsv": tsvector_literal([("A", r["heading_path"]), ("D", r["body"])])}
        cur.execute(
            f"""INSERT INTO kb.search_doc (provision_id, corpus_key, tokenizer, tsv)
                VALUES (%(p)s, %(c)s, %(t)s, {tsv_sql})
                ON CONFLICT (provision_id) DO UPDATE
                SET corpus_key = EXCLUDED.corpus_key, tokenizer = EXCLUDED.tokenizer, tsv = EXCLUDED.tsv,
                    indexed_at = now()""",
            {"p": r["provision_id"], "c": r["corpus_key"], "t": r["tokenizer"], **params},
        )
    return len(rows)


def phrase_limit(tokenizer: str, heading: str, body: str) -> str | None:
    """Why phrase search will miss matches in this provision, or None. Only the tsvector index has limits
    (PostgreSQL's: positions up to 16383, 256 per lexeme); for pg:<config> the count is of words, an estimate."""
    kind = backend(tokenizer)
    if kind == "pdb":
        return None
    if kind == "bigram":
        return limit_exceeded([("A", heading), ("D", body)])
    words = re.findall(r"\w+", f"{heading} {body}".lower())
    if len(words) > MAX_POSITION:
        return f"about {len(words)} words: past word {MAX_POSITION}, phrases cannot be matched"
    counts = Counter(words)
    crowded = [w for w, n in counts.most_common(5) if n > MAX_POSITIONS_PER_LEXEME]
    if crowded:
        return (
            f"{', '.join(crowded)} occur more than {MAX_POSITIONS_PER_LEXEME} times; "
            "phrases using their later occurrences may not be matched"
        )
    return None


def synonyms(cur, corpus_key: str, word: str) -> list[str]:
    """The word and its equivalents in this corpus, both directions."""
    cur.execute(
        """SELECT equivalent AS t FROM kb.synonym WHERE corpus_key = %(c)s AND term = %(w)s
           UNION SELECT term FROM kb.synonym WHERE corpus_key = %(c)s AND equivalent = %(w)s""",
        {"c": corpus_key, "w": word},
    )
    return [word, *sorted(r["t"] for r in cur.fetchall())]


def _filters(filters: dict, params: dict) -> str:
    where = []
    for col in ("issuer", "doc_type"):
        if filters.get(col):
            where.append(f"w.{col} = %({col})s")
            params[col] = filters[col]
    if filters.get("work"):
        where.append("w.cite_key = %(work)s")
        params["work"] = filters["work"]
    return "".join(" AND " + x for x in where)


def search(cur, corpus_key: str, tokenizer: str, query: str, as_of, filters: dict, limit: int) -> list[dict]:
    """Provisions of one corpus in force on as_of that match every word of the query (or a synonym of it)."""
    terms = [synonyms(cur, corpus_key, w) for w in query_words(query)]
    kind = backend(tokenizer)
    sql, params = (pdb_sql if kind == "pdb" else tsvector_sql)(terms, corpus_key, tokenizer, as_of, filters, limit)
    if sql is None:
        return []
    cur.execute(sql, params)
    return cur.fetchall()


def tsvector_sql(terms: list[list[str]], corpus_key: str, tokenizer: str, as_of, filters: dict, limit: int):
    """SQL for the tsvector index (cjk_bigram and pg:<config>). Returns (None, None) for an empty query."""
    params: dict = {"c": corpus_key, "d": as_of, "n": limit}
    if tokenizer == tokenize.NAME:
        lit = tsquery_literal(terms)
        if lit is None:
            return None, None
        params["q"] = lit
        q = "%(q)s::tsquery"
    else:
        params["cfg"] = tokenizer[3:]
        ands = []
        for i, alts in enumerate(terms):
            ors = []
            for j, alt in enumerate(alts):
                params[f"t{i}_{j}"] = alt
                ors.append(f"phraseto_tsquery(%(cfg)s::regconfig, %(t{i}_{j})s)")
            if ors:
                ands.append("(" + " || ".join(ors) + ")")
        if not ands:
            return None, None
        q = "(" + " && ".join(ands) + ")"
    extra = _filters(filters, params)
    sql = f"""SELECT p.provision_id, ts_rank_cd('{WEIGHTS}', d.tsv, q.q, 1) AS rank
                FROM kb.search_doc d
                CROSS JOIN (SELECT {q} AS q) q
                JOIN kb.provision p USING (provision_id)
                JOIN kb.versions_on(%(d)s) v USING (version_id)
                JOIN kb.work w ON w.work_id = v.work_id
               WHERE d.corpus_key = %(c)s AND d.tsv @@ q.q{extra}
               ORDER BY rank DESC, p.provision_id
               LIMIT %(n)s"""
    return sql, params


def pdb_sql(terms: list[list[str]], corpus_key: str, tokenizer: str, as_of, filters: dict, limit: int):
    """SQL for the ParadeDB index: each word (or one of its synonyms) must match the heading path or the body with
    all its tokens (`&&&`); the rank is BM25. Returns (None, None) for an empty query."""
    name = tokenizer[4:]
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise ValueError(f"bad tokenizer name {tokenizer!r}")
    if name == "jieba":
        heading, body, cast = "s.heading_path", "s.body", f"::{JIEBA_QUERY}"
    else:
        heading = f"s.heading_path::pdb.alias('heading_{name}')"
        body = f"s.body::pdb.alias('body_{name}')"
        cast = ""  # the query is tokenised by the field's own tokenizer
    params: dict = {"c": corpus_key, "d": as_of, "n": limit}
    ands = []
    for i, alts in enumerate(terms):
        ors = []
        for j, alt in enumerate(alts):
            if not re.search(r"\w", alt):
                continue  # punctuation alone: no tokens, so it would match nothing; the other backends skip it too
            key = f"t{i}_{j}"
            params[key] = alt
            ors.append(f"{heading} &&& %({key})s{cast} OR {body} &&& %({key})s{cast}")
        if ors:
            ands.append("(" + " OR ".join(ors) + ")")
    if not ands:
        return None, None
    extra = _filters(filters, params)
    sql = f"""SELECT s.provision_id, pdb.score(s.provision_id) AS rank
                FROM kb.search_text s
                JOIN kb.provision p USING (provision_id)
                JOIN kb.versions_on(%(d)s) v USING (version_id)
                JOIN kb.work w ON w.work_id = v.work_id
               WHERE s.corpus_key = %(c)s AND {" AND ".join(ands)}{extra}
               ORDER BY rank DESC, s.provision_id
               LIMIT %(n)s"""
    return sql, params
