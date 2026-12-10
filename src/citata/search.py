"""Full-text search, built-in backend: tsvectors made by `citata.tokenize`, ranked with ts_rank_cd.

Everything that knows how search is stored is in this module and `schema/02_search.sql`, so a deployment can swap
in ParadeDB pg_search (BM25) by replacing these two. Not built: the pg_search backend.

Ranking is PostgreSQL's cover density, not BM25. Heading paths carry weight A and body text weight D, so a word in
a heading counts for more. How good the results are has not been measured for any corpus.
"""

from __future__ import annotations

from citata.tokenize import query_words, tsquery_literal, tsvector_literal

WEIGHTS = "{0.1, 0.2, 0.4, 1.0}"   # D, C, B, A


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


def search(cur, corpus_key: str, tokenizer: str, query: str, as_of, filters: dict, limit: int) -> list[dict]:
    """Provisions of one corpus in force on as_of that match every word of the query (or a synonym of it)."""
    terms = [synonyms(cur, corpus_key, w) for w in query_words(query)]
    q = tsquery_literal(terms, tokenizer)
    if q is None:
        return []
    where, params = [], {"c": corpus_key, "q": q, "d": as_of, "n": limit}
    for col in ("issuer", "doc_type"):
        if filters.get(col):
            where.append(f"w.{col} = %({col})s")
            params[col] = filters[col]
    if filters.get("work"):
        where.append("w.cite_key = %(work)s")
        params["work"] = filters["work"]
    extra = "".join(" AND " + x for x in where)
    cur.execute(
        f"""SELECT p.provision_id, ts_rank_cd('{WEIGHTS}', d.tsv, %(q)s::tsquery, 1) AS rank
              FROM kb.search_doc d
              JOIN kb.provision p USING (provision_id)
              JOIN kb.v_version_live v USING (version_id)
              JOIN kb.work w ON w.work_id = v.work_id
             WHERE d.corpus_key = %(c)s AND d.tsv @@ %(q)s::tsquery
               AND (v.effective_from IS NULL OR v.effective_from <= %(d)s)
               AND (v.effective_to IS NULL OR %(d)s < v.effective_to){extra}
             ORDER BY rank DESC, p.provision_id
             LIMIT %(n)s""",
        params,
    )
    return cur.fetchall()
