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


class UnknownTokenizer(ValueError):
    """This database has no index for the tokenizer named."""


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
    raise UnknownTokenizer(f"unknown tokenizer {tokenizer!r}")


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


def plan(cur, corpus_key: str, tokenizer: str, query: str, as_of, filters: dict, limit: int):
    """What a search runs: the query's words each with its synonyms, and the SQL with its parameters (None, None
    for a query with nothing to search)."""
    terms = [synonyms(cur, corpus_key, w) for w in query_words(query)]
    kind = backend(tokenizer)
    sql, params = (pdb_sql if kind == "pdb" else tsvector_sql)(terms, corpus_key, tokenizer, as_of, filters, limit)
    return terms, sql, params


def search(cur, corpus_key: str, tokenizer: str, query: str, as_of, filters: dict, limit: int) -> list[dict]:
    """Provisions of one corpus in force on as_of that match every word of the query (or a synonym of it)."""
    _, sql, params = plan(cur, corpus_key, tokenizer, query, as_of, filters, limit)
    if sql is None:
        return []
    cur.execute(sql, params)
    return cur.fetchall()


def _tsquery(terms: list[list[str]], tokenizer: str, params: dict) -> str | None:
    """The tsquery expression for the tsvector index, its values added to params; None if nothing can be searched."""
    if tokenizer == tokenize.NAME:
        lit = tsquery_literal(terms)
        if lit is None:
            return None
        params["q"] = lit
        return "%(q)s::tsquery"
    params["cfg"] = tokenizer[3:]
    ands = []
    for i, alts in enumerate(terms):
        ors = []
        for j, alt in enumerate(alts):
            params[f"t{i}_{j}"] = alt
            ors.append(f"phraseto_tsquery(%(cfg)s::regconfig, %(t{i}_{j})s)")
        if ors:
            ands.append("(" + " || ".join(ors) + ")")
    return "(" + " && ".join(ands) + ")" if ands else None


def tsvector_sql(terms: list[list[str]], corpus_key: str, tokenizer: str, as_of, filters: dict, limit: int):
    """SQL for the tsvector index (cjk_bigram and pg:<config>). Returns (None, None) for an empty query."""
    params: dict = {"c": corpus_key, "d": as_of, "n": limit}
    q = _tsquery(terms, tokenizer, params)
    if q is None:
        return None, None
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


def _pdb_name(tokenizer: str) -> str:
    name = tokenizer[4:]
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise UnknownTokenizer(f"bad tokenizer name {tokenizer!r}")
    return name


def _pdb_match(terms: list[list[str]], name: str, params: dict) -> str | None:
    """The condition for the ParadeDB index, its values added to params; None if nothing can be searched."""
    if name == "jieba":
        heading, body, cast = "s.heading_path", "s.body", f"::{JIEBA_QUERY}"
    else:
        heading = f"s.heading_path::pdb.alias('heading_{name}')"
        body = f"s.body::pdb.alias('body_{name}')"
        cast = ""  # the query is tokenised by the field's own tokenizer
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
    return " AND ".join(ands) if ands else None


def pdb_sql(terms: list[list[str]], corpus_key: str, tokenizer: str, as_of, filters: dict, limit: int):
    """SQL for the ParadeDB index: each word (or one of its synonyms) must match the heading path or the body with
    all its tokens (`&&&`); the rank is BM25. Returns (None, None) for an empty query."""
    params: dict = {"c": corpus_key, "d": as_of, "n": limit}
    cond = _pdb_match(terms, _pdb_name(tokenizer), params)
    if cond is None:
        return None, None
    extra = _filters(filters, params)
    sql = f"""SELECT s.provision_id, pdb.score(s.provision_id) AS rank
                FROM kb.search_text s
                JOIN kb.provision p USING (provision_id)
                JOIN kb.versions_on(%(d)s) v USING (version_id)
                JOIN kb.work w ON w.work_id = v.work_id
               WHERE s.corpus_key = %(c)s AND {cond}{extra}
               ORDER BY rank DESC, s.provision_id
               LIMIT %(n)s"""
    return sql, params


# ----------------------------------------------------------------------------------------------- explaining
# For the browsing pages: how a word is cut, what a provision's index holds, and whether one word matches one
# provision. Read only; nothing here is used to answer a search.


def _pdb_field(cur, name: str, column: str) -> str:
    """The tokenizer expression of one ParadeDB field (`pdb.jieba('chinese_convert=t2s')`), read from the index
    definition, so the tokens shown are the ones the index made."""
    cur.execute(
        """SELECT indexdef FROM pg_indexes WHERE schemaname = 'kb' AND tablename = 'search_text'
             AND indexdef ILIKE '%%using paradedb%%'"""
    )
    row = cur.fetchone()
    if row is None:
        raise UnknownTokenizer("there is no ParadeDB index in this database")
    stem = "heading" if column == "heading_path" else "body"  # aliases are heading_<name> and body_<name>
    for m in re.finditer(r"\(\(" + column + r"\)::(pdb\.\w+(?:\([^)]*\))?)\)", row["indexdef"]):
        expr = m.group(1)
        alias = re.search(r"alias=(\w+)", expr)
        if (alias.group(1) if alias else None) == (None if name == "jieba" else f"{stem}_{name}"):
            return expr
    raise UnknownTokenizer(f"the ParadeDB index has no field for pdb:{name}")


def query_tokens(cur, tokenizer: str, text: str) -> dict:
    """How one query word (or synonym) is cut: `tokens`, and `query`, the expression the index is asked with."""
    kind = backend(tokenizer)
    if kind == "bigram":
        return {"tokens": [t for run in tokenize.runs(text) for t in run], "query": tsquery_literal([[text]]) or ""}
    if kind == "pg":
        cur.execute("SELECT phraseto_tsquery(%s::regconfig, %s)::text AS q", (tokenizer[3:], text))
        q = cur.fetchone()["q"]
        return {"tokens": re.findall(r"'((?:[^']|'')*)'", q), "query": q}
    name = _pdb_name(tokenizer)
    expr = JIEBA_QUERY if name == "jieba" else _pdb_field(cur, name, "body")
    cur.execute(f"SELECT %s::{expr}::text[] AS t", (text,))
    return {"tokens": list(cur.fetchone()["t"] or []), "query": f"&&& {text!r}::{expr}"}


def indexed(cur, tokenizer: str, provision_id: int) -> dict | None:
    """What the index holds for one provision, None if it is not indexed for this tokenizer: `tsvector` (lexemes with positions;
    weight A is the heading path) for the tsvector index, `heading` and `body` tokens for ParadeDB."""
    if backend(tokenizer) != "pdb":
        cur.execute(
            """SELECT tokenizer, tsv::text AS tsv, indexed_at FROM kb.search_doc
                WHERE provision_id = %s AND tokenizer = %s""",  # a row made for an earlier tokenizer is not searched
            (provision_id, tokenizer),
        )
        r = cur.fetchone()
        return None if r is None else {"tokenizer": r["tokenizer"], "tsvector": r["tsv"], "indexed_at": r["indexed_at"]}
    name = _pdb_name(tokenizer)
    cur.execute("SELECT heading_path, body, indexed_at FROM kb.search_text WHERE provision_id = %s", (provision_id,))
    r = cur.fetchone()
    if r is None:
        return None
    out: dict = {"tokenizer": tokenizer, "indexed_at": r["indexed_at"]}
    for key, column in (("heading", "heading_path"), ("body", "body")):
        cur.execute(f"SELECT %s::{_pdb_field(cur, name, column)}::text[] AS t", (r[column],))
        out[key] = list(cur.fetchone()["t"] or [])
    return out


def matches(cur, tokenizer: str, provision_id: int, text: str) -> bool | None:
    """Whether one query word (or synonym) matches one provision in the index, as a search would test it; None if
    the provision is not indexed or the word has nothing to search."""
    params: dict = {"p": provision_id}
    if backend(tokenizer) == "pdb":
        cond = _pdb_match([[text]], _pdb_name(tokenizer), params)
        if cond is None:
            return None
        cur.execute("SELECT 1 FROM kb.search_text WHERE provision_id = %(p)s", params)
        if cur.fetchone() is None:
            return None
        cur.execute(
            f"SELECT EXISTS (SELECT 1 FROM kb.search_text s WHERE s.provision_id = %(p)s AND {cond}) AS m", params
        )
        return cur.fetchone()["m"]
    q = _tsquery([[text]], tokenizer, params)
    if q is None:
        return None
    params["tok"] = tokenizer  # a row made for an earlier tokenizer is not searched: not indexed
    cur.execute(
        f"SELECT d.tsv @@ {q} AS m FROM kb.search_doc d WHERE d.provision_id = %(p)s AND d.tokenizer = %(tok)s", params
    )
    r = cur.fetchone()
    return None if r is None else r["m"]
