"""Full-text search. The corpus's tokenizer picks the backend:

    cjk_bigram, simple   built-in (`schema/02_search.sql`): tokens made in Python by `citata.tokenize`, stored as a
                         tsvector, ranked with ts_rank_cd. Needs nothing beyond PostgreSQL. Heading paths carry weight
                         A and body text weight D. Every word must match as a phrase.
    jieba                ParadeDB pg_search (`schema/03_pg_search.sql`, optional): BM25 over heading path and body,
                         tokenised by jieba inside the database. Every word must match (all of its jieba tokens, in
                         any order). Written against ParadeDB's documentation; NOT YET RUN against the extension.

Both apply the same filters (corpus, as_of, issuer, doc_type, work), widen each word with the corpus's synonyms, and
return (provision_id, rank). Ranks from the two backends are on different scales; a search over corpora that use
different backends interleaves them by rank anyway, which is a known weakness.

This module and the two schema files are the only places that know how search is stored. How good either backend
is has not been measured for any corpus.
"""

from __future__ import annotations

from citata.tokenize import TOKENIZERS, query_words, tsquery_literal, tsvector_literal

WEIGHTS = "{0.1, 0.2, 0.4, 1.0}"   # D, C, B, A
PG_SEARCH = ("jieba",)            # tokenizers served by the pg_search index; its field tokenizer is set in 03_pg_search.sql
# How a query word is cut for pg_search: whole words only, as ParadeDB advises for queries in search mode.
PG_QUERY_CAST = "pdb.jieba('search_mode=false', 'chinese_convert=t2s')"


def known_tokenizers(cur) -> tuple[str, ...]:
    """Tokenizers a corpus may name here: the built-in ones, plus jieba where the pg_search index exists."""
    cur.execute("SELECT to_regclass('kb.search_text') IS NOT NULL AS ok")
    row = cur.fetchone()
    return TOKENIZERS + (PG_SEARCH if row and row["ok"] else ())


def index_version(cur, version_id: int) -> int:
    """(Re)index every provision of one version with its corpus's tokeniser. Returns the number indexed."""
    cur.execute(
        """SELECT p.provision_id, p.heading_path, p.body, w.corpus_key, c.tokenizer
             FROM kb.provision p JOIN kb.version v USING (version_id) JOIN kb.work w USING (work_id)
             JOIN kb.corpus c USING (corpus_key) WHERE p.version_id = %s""",
        (version_id,),
    )
    rows = cur.fetchall()
    for r in rows:
        if r["tokenizer"] in PG_SEARCH:
            cur.execute(
                """INSERT INTO kb.search_text (provision_id, corpus_key, heading_path, body) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (provision_id) DO UPDATE SET corpus_key = EXCLUDED.corpus_key,
                       heading_path = EXCLUDED.heading_path, body = EXCLUDED.body, indexed_at = now()""",
                (r["provision_id"], r["corpus_key"], r["heading_path"], r["body"]),
            )
            continue
        tsv = tsvector_literal([("A", r["heading_path"]), ("D", r["body"])], r["tokenizer"])
        cur.execute(
            """INSERT INTO kb.search_doc (provision_id, corpus_key, tokenizer, tsv) VALUES (%s, %s, %s, %s::tsvector)
               ON CONFLICT (provision_id) DO UPDATE
               SET corpus_key = EXCLUDED.corpus_key, tokenizer = EXCLUDED.tokenizer, tsv = EXCLUDED.tsv,
                   indexed_at = now()""",
            (r["provision_id"], r["corpus_key"], r["tokenizer"], tsv),
        )
    return len(rows)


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


IN_FORCE = """(v.effective_from IS NULL OR v.effective_from <= %(d)s)
               AND (v.effective_to IS NULL OR %(d)s < v.effective_to)"""


def search(cur, corpus_key: str, tokenizer: str, query: str, as_of, filters: dict, limit: int) -> list[dict]:
    """Provisions of one corpus in force on as_of that match every word of the query (or a synonym of it)."""
    terms = [synonyms(cur, corpus_key, w) for w in query_words(query)]
    if tokenizer in PG_SEARCH:
        sql, params = pg_search_sql(terms, corpus_key, as_of, filters, limit)
        if sql is None:
            return []
        cur.execute(sql, params)
        return cur.fetchall()
    q = tsquery_literal(terms, tokenizer)
    if q is None:
        return []
    params = {"c": corpus_key, "q": q, "d": as_of, "n": limit}
    extra = _filters(filters, params)
    cur.execute(
        f"""SELECT p.provision_id, ts_rank_cd('{WEIGHTS}', d.tsv, %(q)s::tsquery, 1) AS rank
              FROM kb.search_doc d
              JOIN kb.provision p USING (provision_id)
              JOIN kb.v_version_live v USING (version_id)
              JOIN kb.work w ON w.work_id = v.work_id
             WHERE d.corpus_key = %(c)s AND d.tsv @@ %(q)s::tsquery
               AND {IN_FORCE}{extra}
             ORDER BY rank DESC, p.provision_id
             LIMIT %(n)s""",
        params,
    )
    return cur.fetchall()


def pg_search_sql(terms: list[list[str]], corpus_key: str, as_of, filters: dict, limit: int):
    """SQL for the pg_search backend: each word (or one of its synonyms) must match the heading path or the body
    with all its tokens (`&&&`); the rank is pg_search's BM25 score. Returns (None, None) for an empty query."""
    params: dict = {"c": corpus_key, "d": as_of, "n": limit}
    ands = []
    for i, alts in enumerate(terms):
        ors = []
        for j, alt in enumerate(alts):
            key = f"t{i}_{j}"
            params[key] = alt
            ors.append(f"s.heading_path &&& %({key})s::{PG_QUERY_CAST} OR s.body &&& %({key})s::{PG_QUERY_CAST}")
        if ors:
            ands.append("(" + " OR ".join(ors) + ")")
    if not ands:
        return None, None
    extra = _filters(filters, params)
    sql = f"""SELECT s.provision_id, pdb.score(s.provision_id) AS rank
                FROM kb.search_text s
                JOIN kb.provision p USING (provision_id)
                JOIN kb.v_version_live v USING (version_id)
                JOIN kb.work w ON w.work_id = v.work_id
               WHERE s.corpus_key = %(c)s AND {" AND ".join(ands)}
                 AND {IN_FORCE}{extra}
               ORDER BY rank DESC, s.provision_id
               LIMIT %(n)s"""
    return sql, params
