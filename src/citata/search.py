"""Full-text search. A corpus's `tokenizer` names where its text is tokenised, and so which index serves it:

    pdb:<name>     ParadeDB pg_search (`src/citata/schema/pg_search.sql`, optional): BM25 inside the database.
                   Each name is a pair of indexed fields in that file: `pdb:jieba` is the unaliased heading_path and
                   body (Chinese), and any other `pdb:<name>` is the pair aliased `heading_<name>` and
                   `body_<name>` (shipped: `icu` for most languages, `english` with stemming and stop words). A new
                   language is a new pair there; no code change. Every word must match with all its tokens (`&&&`).
    pg:<config>    PostgreSQL's own text search (`src/citata/schema/search.sql`), with any installed configuration:
                   `pg:english`, `pg:french`, `pg:simple`, ... (stemming and stop words per language). Every word
                   must match as a phrase; ranked with ts_rank_cd, headings weighted up.
    cjk_bigram     Chinese, Japanese and Korean on plain PostgreSQL: tokens made in Python by `citata.tokenize`,
                   stored in the same tsvector index, ranked the same way.
    bm25:<name>    The same tsvector index finds the provisions (`bm25:cjk_bigram` as cjk_bigram does, `bm25:<config>`
                   as pg:<config> does) and ranks them when every word is required; when any word will do,
                   pg_textsearch (Tiger Data, PostgreSQL licence; `src/citata/schema/bm25.sql`, optional) ranks them
                   by BM25 (`_rank`), from a copy of the text in `kb.search_bm25`: the bigrams joined by spaces under
                   the `simple` configuration, or the text under <config>. Each name is a partial index there,
                   `search_bm25_<name>`; a new language is a new index, no code change.

All three apply the same filters (corpus, as_of, issuer, doc_type, work), widen each word with the corpus's synonyms,
and return (provision_id, rank). Before either the text is indexed or a query word is looked up, both pass through
the same normalising for the corpus's language (`citata.normalize`: for Chinese, full-width forms, variant
characters and numbers written in Chinese numerals), and so do the synonyms.

A search matches every word (`match="all"`, the default) or any word (`match="any"`). Any-word search is for text
typed as a sentence or a question, where requiring every word finds nothing: ParadeDB matches any token of any
word (`|||`) and BM25 ranks provisions that share the rarer words first, and so does bm25:<name>; the tsvector
index alone matches any token and ranks with ts_rank_cd, which has no idea which tokens are rare, so on cjk_bigram
it is much weaker. Only the version of each work in force on as_of is searched (`kb.versions_on`).
The tsvector index inherits PostgreSQL's limits (positions up to 16383, 256 per lexeme): in a provision past them
phrases are missed, and a load warns about every such provision (`phrase_limit`); bm25:<name> finds provisions
through it, so it has them too. ParadeDB has no such limits. BM25 and ts_rank_cd are on different scales; a search
over corpora served by different indexes interleaves them by rank anyway, which is a known weakness.

This module and the schema files are the only places that know how search is stored. The pdb:jieba path is
tested in CI on ParadeDB 0.27.2 (PostgreSQL 18), bm25:<name> on PostgreSQL 18 with pg_textsearch (deploy/postgres).
cjk_bigram, pdb:jieba and bm25:cjk_bigram have been measured on Chinese laws and auditing standards (AGENTS.md);
pg:<config>, bm25:<config> and the other pdb: tokenizers have not been measured.
"""

from __future__ import annotations

import re
from collections import Counter

from citata import tokenize
from citata.normalize import for_language, label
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


class UnknownMatch(ValueError):
    """A match mode other than "all" or "any"."""


WEIGHTS = "{0.1, 0.2, 0.4, 1.0}"  # D, C, B, A
DF_CHUNK = 100  # document frequencies counted per statement on ParadeDB
# How a query word is cut for pdb:jieba: whole words only, as ParadeDB advises for queries in search mode.
JIEBA_QUERY = "pdb.jieba('search_mode=false', 'chinese_convert=t2s')"


def backend(tokenizer: str) -> str:
    if tokenizer == tokenize.NAME:
        return "bigram"
    if tokenizer.startswith("pg:"):
        return "pg"
    if tokenizer.startswith("pdb:"):
        return "pdb"
    if tokenizer.startswith("bm25:"):
        return "bm25"
    raise UnknownTokenizer(f"unknown tokenizer {tokenizer!r}")


def _bm25_name(tokenizer: str) -> str:
    name = tokenizer[5:]
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise UnknownTokenizer(f"bad tokenizer name {tokenizer!r}")
    return name


def tsv_tokenizer(tokenizer: str) -> str:
    """The tokenizer whose tsvector finds a corpus's provisions: itself for cjk_bigram and pg:<config>; for
    bm25:<name>, cjk_bigram or pg:<name>, since BM25 only ranks what the tsvector index finds."""
    if backend(tokenizer) != "bm25":
        return tokenizer
    name = _bm25_name(tokenizer)
    return tokenize.NAME if name == tokenize.NAME else f"pg:{name}"


def bm25_index(tokenizer: str) -> str:
    """The pg_textsearch index that ranks a bm25:<name> corpus (`src/citata/schema/bm25.sql`)."""
    return f"kb.search_bm25_{_bm25_name(tokenizer)}"


def _bm25_text(tokenizer: str, heading: str, body: str) -> str:
    """The copy of a provision's text that pg_textsearch ranks: for bm25:cjk_bigram its bigrams (and words)
    joined by spaces, so the `simple` configuration takes each as one token; for bm25:<config>, the text itself."""
    if tsv_tokenizer(tokenizer) == tokenize.NAME:
        return " ".join(t for text in (heading, body) for run in tokenize.runs(text) for t in run)
    return f"{heading}\n{body}"


def _bm25_query(tokenizer: str, terms: list[list[str]]) -> str:
    """The text pg_textsearch ranks with: every form of every word (synonyms and variants included), cut as
    `_bm25_text` cuts the indexed text, each token once."""
    if tsv_tokenizer(tokenizer) == tokenize.NAME:
        toks = (t for alts in terms for a in alts for run in tokenize.runs(a) for t in run)
    else:
        toks = (a for alts in terms for a in alts)
    return " ".join(dict.fromkeys(toks))


def _require_bm25_index(cur, tokenizer: str) -> None:
    """Raise UnknownTokenizer unless the pg_textsearch index that ranks this bm25:<name> corpus exists (a corpus
    whose tokenizer was set by hand may name one that does not), as a missing ParadeDB field does."""
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS h", (bm25_index(tokenizer),))
    if not cur.fetchone()["h"]:
        raise UnknownTokenizer(f"{tokenizer} has no index {bm25_index(tokenizer)} (src/citata/schema/bm25.sql)")


def _has_bm25_table(cur) -> bool:
    cur.execute("SELECT to_regclass('kb.search_bm25') IS NOT NULL AS h")
    return cur.fetchone()["h"]


def known_tokenizers(cur) -> tuple[str, ...]:
    """Tokenizers a corpus may name in this database: cjk_bigram, pg:<each installed text search configuration>,
    where the ParadeDB index exists, pdb:<each field pair it has>, and where pg_textsearch's table exists,
    bm25:<name> for each of its indexes search_bm25_<name> (cjk_bigram, or an installed configuration). A
    configuration counts only where the session's search path finds it by its bare name, as indexing and queries
    name it."""
    cur.execute("SELECT cfgname FROM pg_ts_config WHERE pg_ts_config_is_visible(oid) ORDER BY cfgname")
    configs = [r["cfgname"] for r in cur.fetchall()]
    out = [tokenize.NAME, *(f"pg:{c}" for c in configs)]
    cur.execute(
        """SELECT indexname FROM pg_indexes WHERE schemaname = 'kb' AND tablename = 'search_bm25'
             AND indexname LIKE 'search\\_bm25\\_%%' AND indexdef ILIKE '%%using bm25%%' ORDER BY indexname"""
    )
    for r in cur.fetchall():
        name = r["indexname"][len("search_bm25_") :]
        if name == tokenize.NAME or name in configs:
            out.append(f"bm25:{name}")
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
        """SELECT p.provision_id, p.heading_path, p.body, w.corpus_key, c.tokenizer, c.language
             FROM kb.provision p JOIN kb.version v USING (version_id) JOIN kb.work w USING (work_id)
             JOIN kb.corpus c USING (corpus_key) WHERE p.version_id = %s""",
        (version_id,),
    )
    rows = cur.fetchall()
    bm25_table = _has_bm25_table(cur) if rows else False
    for r in rows:
        kind = backend(r["tokenizer"])
        norm = for_language(r["language"], r["tokenizer"])
        r = {
            **r,
            "heading_path": norm(r["heading_path"]),
            "body": norm(r["body"]),
            "norm": label(r["language"], r["tokenizer"]),
        }
        if kind == "pdb":
            cur.execute(
                """INSERT INTO kb.search_text (provision_id, corpus_key, heading_path, body, normalized)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (provision_id) DO UPDATE SET corpus_key = EXCLUDED.corpus_key,
                       heading_path = EXCLUDED.heading_path, body = EXCLUDED.body, normalized = EXCLUDED.normalized,
                       indexed_at = now()""",
                (r["provision_id"], r["corpus_key"], r["heading_path"], r["body"], r["norm"]),
            )
            if bm25_table:  # the corpus left bm25:<name>: its copy would weigh on that index's statistics
                cur.execute("DELETE FROM kb.search_bm25 WHERE provision_id = %s", (r["provision_id"],))
            continue
        base = tsv_tokenizer(r["tokenizer"])
        if base != tokenize.NAME:
            tsv_sql = (
                "setweight(to_tsvector(%(cfg)s::regconfig, %(h)s), 'A') || "
                "setweight(to_tsvector(%(cfg)s::regconfig, %(b)s), 'D')"
            )
            params = {"cfg": base[3:], "h": r["heading_path"], "b": r["body"]}
        else:
            tsv_sql = "%(tsv)s::tsvector"
            params = {"tsv": tsvector_literal([("A", r["heading_path"]), ("D", r["body"])])}
        cur.execute(
            f"""INSERT INTO kb.search_doc (provision_id, corpus_key, tokenizer, tsv, normalized)
                VALUES (%(p)s, %(c)s, %(t)s, {tsv_sql}, %(nz)s)
                ON CONFLICT (provision_id) DO UPDATE
                SET corpus_key = EXCLUDED.corpus_key, tokenizer = EXCLUDED.tokenizer, tsv = EXCLUDED.tsv,
                    normalized = EXCLUDED.normalized, indexed_at = now()""",
            {"p": r["provision_id"], "c": r["corpus_key"], "t": r["tokenizer"], "nz": r["norm"], **params},
        )
        if kind == "bm25":
            if not bm25_table:
                raise UnknownTokenizer(f"{r['tokenizer']} needs src/citata/schema/bm25.sql (pg_textsearch)")
            cur.execute(
                """INSERT INTO kb.search_bm25 (provision_id, corpus_key, tokenizer, body)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (provision_id) DO UPDATE SET corpus_key = EXCLUDED.corpus_key,
                       tokenizer = EXCLUDED.tokenizer, body = EXCLUDED.body, indexed_at = now()""",
                (
                    r["provision_id"],
                    r["corpus_key"],
                    r["tokenizer"],
                    _bm25_text(r["tokenizer"], r["heading_path"], r["body"]),
                ),
            )
        elif bm25_table:  # as above
            cur.execute("DELETE FROM kb.search_bm25 WHERE provision_id = %s", (r["provision_id"],))
    return len(rows)


def phrase_limit(tokenizer: str, heading: str, body: str, language: str = "") -> str | None:
    """Why phrase search will miss matches in this provision, or None. Only the tsvector index has limits
    (PostgreSQL's: positions up to 16383, 256 per lexeme); for pg:<config> the count is of words, an estimate.
    The text is normalised for the corpus's language first, as it is indexed."""
    norm = for_language(language, tokenizer)
    heading, body = norm(heading), norm(body)
    kind = backend(tsv_tokenizer(tokenizer))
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


def stale(cur, corpus_key: str, tokenizer: str) -> bool:
    """Whether some of this corpus's index rows were made with other normalising than its language gets now (or by
    a citata from before normalising), so that queries and indexed text may not meet: run `citata reindex`."""
    table = "kb.search_text" if backend(tokenizer) == "pdb" else "kb.search_doc"
    cur.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'kb' AND table_name = %s"
        " AND column_name = 'normalized'",
        (table[3:],),
    )
    if cur.fetchone() is None:
        return True
    cur.execute(
        f"SELECT EXISTS (SELECT 1 FROM {table} WHERE corpus_key = %s AND normalized <> %s) AS s",
        (corpus_key, label(language(cur, corpus_key), tokenizer)),
    )
    return cur.fetchone()["s"]


def language(cur, corpus_key: str) -> str:
    cur.execute("SELECT language FROM kb.corpus WHERE corpus_key = %s", (corpus_key,))
    r = cur.fetchone()
    return r["language"] if r else ""


def synonyms(cur, corpus_key: str, norm) -> dict[str, list[str]]:
    """Each term of this corpus's synonym list, normalised, with its equivalents (both directions), normalised."""
    cur.execute("SELECT term, equivalent FROM kb.synonym WHERE corpus_key = %s", (corpus_key,))
    out: dict[str, set[str]] = {}
    for r in cur.fetchall():
        a, b = norm(r["term"]), norm(r["equivalent"])
        if a != b:
            out.setdefault(a, set()).add(b)
            out.setdefault(b, set()).add(a)
    return {k: sorted(v) for k, v in out.items()}


CJK_TERM = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]{2,}")
MAX_VARIANTS = 16  # forms of one query word with compound variants, itself and its whole-word synonyms included


def terms(cur, corpus_key: str, query: str, tokenizer: str, compounds: bool = False) -> list[list[str]]:
    """The query's words, normalised, each followed by its synonyms: what is searched for, one list per word.

    A Chinese word is often a compound of listed terms written without a space (保存期限: 保存 + 期限). With
    `compounds`, a listed term of two or more CJK characters inside a word is replaced by each of its equivalents
    too (保管期限, 保存年限, ...), longest terms first, up to MAX_VARIANTS forms. Words in other scripts are matched
    whole only.
    """
    norm = for_language(language(cur, corpus_key), tokenizer)
    syn = synonyms(cur, corpus_key, norm)
    parts = sorted((k for k in syn if CJK_TERM.fullmatch(k)), key=len, reverse=True)
    out = []
    for w in query_words(query):
        n = norm(w)
        forms = [n, *(x for x in syn.get(n, []) if x != n)]
        if compounds:
            forms = _variants(forms, parts, syn)
        out.append(forms)
    return out


def _variants(forms: list[str], parts: list[str], syn: dict[str, list[str]]) -> list[str]:
    """forms, then forms with a listed term inside replaced by an equivalent, until MAX_VARIANTS forms in all (the
    whole-word synonyms already in forms are all kept). Stops at the cap, so a long word holding many listed terms
    costs at most MAX_VARIANTS forms per term."""
    seen = set(forms)
    out = list(forms)
    for k in parts:
        for f in list(out):
            if k == f or k not in f:
                continue
            for e in syn[k]:
                if len(out) >= max(MAX_VARIANTS, len(forms)):
                    return out
                v = f.replace(k, e)
                if v not in seen:
                    seen.add(v)
                    out.append(v)
    return out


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


MATCHES = ("all", "any")


def plan(
    cur,
    corpus_key: str,
    tokenizer: str,
    query: str,
    as_of,
    filters: dict,
    limit: int,
    match: str = "all",
    compounds: bool = False,
):
    """What a search runs: the query's words, normalised, each with its synonyms (and with `compounds`, the
    variants `terms` makes inside compound words), and the SQL with its parameters (None, None for a query with
    nothing to search)."""
    if match not in MATCHES:
        raise UnknownMatch(f"match must be one of {MATCHES}, not {match!r}")
    t = terms(cur, corpus_key, query, tokenizer, compounds)
    kind = backend(tokenizer)
    if kind == "bm25" and match == "any":
        _require_bm25_index(cur, tokenizer)
    sql, params = (pdb_sql if kind == "pdb" else tsvector_sql)(t, corpus_key, tokenizer, as_of, filters, limit, match)
    return t, sql, params


def search(
    cur,
    corpus_key: str,
    tokenizer: str,
    query: str,
    as_of,
    filters: dict,
    limit: int,
    match: str = "all",
    compounds: bool = False,
) -> list[dict]:
    """Provisions of one corpus in force on as_of that match every word of the query (or a synonym of it), or with
    match="any", at least one. `compounds`: see `terms`."""
    _, sql, params = plan(cur, corpus_key, tokenizer, query, as_of, filters, limit, match, compounds)
    if sql is None:
        return []
    cur.execute(sql, params)
    return cur.fetchall()


def _tsquery(terms: list[list[str]], tokenizer: str, params: dict, match: str = "all") -> str | None:
    """The tsquery expression for the tsvector index, its values added to params; None if nothing can be searched.
    match="all": every word, each as a phrase; "any": any token of any word (cjk_bigram) or any word (pg:<config>,
    whose words are already the tokens, except a word with Chinese, Japanese or Korean in it, which the
    configuration may cut into several: any of those). bm25:<name> is matched as the tokenizer it is filtered with."""
    tokenizer = tsv_tokenizer(tokenizer)
    if tokenizer == tokenize.NAME:
        lit = tsquery_literal(terms, any_token=match == "any")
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
            if match == "any" and tokenize.RE_CJK.search(alt):
                # a Chinese word splitter cuts a run with no spaces (a question typed as a sentence) into many
                # words: any of them will do
                ors.append(f"replace(plainto_tsquery(%(cfg)s::regconfig, %(t{i}_{j})s)::text, ' & ', ' | ')::tsquery")
            else:
                ors.append(f"phraseto_tsquery(%(cfg)s::regconfig, %(t{i}_{j})s)")
        if ors:
            ands.append("(" + " || ".join(ors) + ")")
    joiner = " || " if match == "any" else " && "
    return "(" + joiner.join(ands) + ")" if ands else None


def tsvector_sql(
    terms: list[list[str]], corpus_key: str, tokenizer: str, as_of, filters: dict, limit: int, match: str = "all"
):
    """SQL for the tsvector index (cjk_bigram, pg:<config>, and bm25:<name>, ranked by BM25); a row indexed for
    another tokenizer (the corpus's tokenizer changed and it was not reindexed) is not searched. Returns (None, None)
    for an empty query."""
    params: dict = {"c": corpus_key, "tok": tokenizer, "d": as_of, "n": limit}
    q = _tsquery(terms, tokenizer, params, match)
    if q is None:
        return None, None
    extra = _filters(filters, params)
    rank, bm25 = _rank(tokenizer, "q.q", _bm25_query(tokenizer, terms), params, match)
    sql = f"""SELECT p.provision_id, {rank} AS rank
                FROM kb.search_doc d{bm25}
                CROSS JOIN (SELECT {q} AS q) q
                JOIN kb.provision p ON p.provision_id = d.provision_id
                JOIN kb.versions_on(%(d)s) v USING (version_id)
                JOIN kb.work w ON w.work_id = v.work_id
               WHERE d.corpus_key = %(c)s AND d.tokenizer = %(tok)s AND d.tsv @@ q.q{extra}
               ORDER BY rank DESC, p.provision_id
               LIMIT %(n)s"""
    return sql, params


def _rank(tokenizer: str, tsquery: str, bm25_query: str, params: dict, match: str = "all") -> tuple[str, str]:
    """The rank expression for a provision found in kb.search_doc `d`, and the join it needs: ts_rank_cd, or for
    bm25:<name> with match="any" the BM25 score of its copy in kb.search_bm25 `b` (pg_textsearch's `<@>` is the
    score negated). Every word required, ts_rank_cd ranks bm25:<name> too: each hit has every word, and how close
    they stand and whether the heading has them separate hits better than how rare the words are. On the 75 Chinese
    questions (AGENTS.md) BM25 for every word put an answer first for 35 first queries, ts_rank_cd for 43; for any
    word, BM25 is what finds the answer to a question typed as a sentence."""
    if backend(tokenizer) != "bm25" or match != "any":
        return f"ts_rank_cd('{WEIGHTS}', d.tsv, {tsquery}, 1)", ""
    params["bq"], params["bx"] = bm25_query, bm25_index(tokenizer)
    return (
        "-(b.body <@> to_bm25query(%(bq)s, %(bx)s))",
        "\n                JOIN kb.search_bm25 b ON b.provision_id = d.provision_id AND b.tokenizer = d.tokenizer",
    )


def _pdb_name(tokenizer: str) -> str:
    name = tokenizer[4:]
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise UnknownTokenizer(f"bad tokenizer name {tokenizer!r}")
    return name


def _pdb_match(terms: list[list[str]], name: str, params: dict, match: str = "all") -> str | None:
    """The condition for the ParadeDB index, its values added to params; None if nothing can be searched.
    match="all": every word with all its tokens (`&&&`); "any": any token of any word (`|||`)."""
    if name == "jieba":
        heading, body, cast = "s.heading_path", "s.body", f"::{JIEBA_QUERY}"
    else:
        heading = f"s.heading_path::pdb.alias('heading_{name}')"
        body = f"s.body::pdb.alias('body_{name}')"
        cast = ""  # the query is tokenised by the field's own tokenizer
    op = "|||" if match == "any" else "&&&"
    ands = []
    for i, alts in enumerate(terms):
        ors = []
        for j, alt in enumerate(alts):
            if not re.search(r"\w", alt):
                continue  # punctuation alone: no tokens, so it would match nothing; the other backends skip it too
            key = f"t{i}_{j}"
            params[key] = alt
            ors.append(f"{heading} {op} %({key})s{cast} OR {body} {op} %({key})s{cast}")
        if ors:
            ands.append("(" + " OR ".join(ors) + ")")
    if not ands:
        return None
    # In brackets: the caller joins this to its other conditions with AND, and OR binds more loosely than AND.
    return "(" + (" OR " if match == "any" else " AND ").join(ands) + ")"


def _pdb_term(token: str, name: str, params: dict, key: str = "t") -> str:
    """The condition for one token exactly as the ParadeDB index holds it (`===`: not cut or stemmed again, since
    stemming a stem can change it), in the heading path or the body; its value added to params."""
    if name == "jieba":
        heading, body = "s.heading_path", "s.body"
    else:
        heading, body = f"s.heading_path::pdb.alias('heading_{name}')", f"s.body::pdb.alias('body_{name}')"
    params[key] = token
    return f"({heading} === %({key})s OR {body} === %({key})s)"


def pdb_sql(
    terms: list[list[str]], corpus_key: str, tokenizer: str, as_of, filters: dict, limit: int, match: str = "all"
):
    """SQL for the ParadeDB index: each word (or one of its synonyms) must match the heading path or the body with
    all its tokens (`&&&`), or with match="any" any token of any word must (`|||`); the rank is BM25. Returns
    (None, None) for an empty query."""
    params: dict = {"c": corpus_key, "d": as_of, "n": limit}
    cond = _pdb_match(terms, _pdb_name(tokenizer), params, match)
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
# provision. Read only; of these only query_tokens plays a part in a search (`Service._searchable`).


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
    kind = backend(tsv_tokenizer(tokenizer))
    if kind == "bigram":
        return {"tokens": [t for run in tokenize.runs(text) for t in run], "query": tsquery_literal([[text]]) or ""}
    if kind == "pg":
        cur.execute("SELECT phraseto_tsquery(%s::regconfig, %s)::text AS q", (tsv_tokenizer(tokenizer)[3:], text))
        q = cur.fetchone()["q"]
        return {"tokens": re.findall(r"'((?:[^']|'')*)'", q), "query": q}
    name = _pdb_name(tokenizer)
    expr = JIEBA_QUERY if name == "jieba" else _pdb_field(cur, name, "body")
    cur.execute(f"SELECT %s::{expr}::text[] AS t", (text,))
    return {"tokens": list(cur.fetchone()["t"] or []), "query": f"&&& {text!r}::{expr}"}


def indexed(cur, tokenizer: str, provision_id: int) -> dict | None:
    """What the index holds for one provision, None if it is not indexed for this tokenizer: `tsvector` (lexemes with positions;
    weight A is the heading path) for the tsvector index, with `bm25_text` (the copy BM25 ranks) for bm25:<name>,
    `heading` and `body` tokens for ParadeDB."""
    if backend(tokenizer) != "pdb":
        cur.execute(
            """SELECT tokenizer, tsv::text AS tsv, indexed_at FROM kb.search_doc
                WHERE provision_id = %s AND tokenizer = %s""",  # a row made for an earlier tokenizer is not searched
            (provision_id, tokenizer),
        )
        r = cur.fetchone()
        if r is None:
            return None
        out = {"tokenizer": r["tokenizer"], "tsvector": r["tsv"], "indexed_at": r["indexed_at"]}
        if backend(tokenizer) == "bm25":  # found through the tsvector, ranked from its copy: needs both
            if not _has_bm25_table(cur):
                return None
            cur.execute(
                "SELECT body FROM kb.search_bm25 WHERE provision_id = %s AND tokenizer = %s", (provision_id, tokenizer)
            )
            b = cur.fetchone()
            if b is None:
                return None
            out["bm25_text"] = b["body"]
        return out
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


# ----------------------------------------------------------------------------------------------- expanding
# For expand_question (`citata.expand`): the tokens of a text as the index cuts them, and how many provisions of a corpus
# hold each token. Read only.


def text_tokens(cur, tokenizer: str, language: str, texts: list[str]) -> list[list[str]]:
    """The tokens of each text, in order and with repeats, as the index cuts a provision's body: normalised for the
    corpus's language, then bigrams (cjk_bigram, a lone character only where it stands alone), the configuration's
    lexemes (pg:<config>: stemmed, stop words dropped), or the body field's tokens (pdb:<name>)."""
    norm = for_language(language, tokenizer)
    texts = [norm(t) for t in texts]
    if not texts:
        return []
    kind = backend(tsv_tokenizer(tokenizer))
    if kind == "bigram":
        return [[t for run in tokenize.runs(text) for t in run] for text in texts]
    if kind == "pg":
        cur.execute(
            """SELECT ARRAY(SELECT u.lexeme FROM unnest(to_tsvector(%(cfg)s::regconfig, x.t)) u
                              CROSS JOIN LATERAL unnest(u.positions) AS p(pos) ORDER BY p.pos) AS toks
                 FROM unnest(%(texts)s::text[]) WITH ORDINALITY AS x(t, o) ORDER BY x.o""",
            {"cfg": tsv_tokenizer(tokenizer)[3:], "texts": texts},
        )
        return [list(r["toks"] or []) for r in cur.fetchall()]
    expr = _pdb_field(cur, _pdb_name(tokenizer), "body")
    cur.execute(
        f"SELECT x.t::{expr}::text[] AS toks FROM unnest(%(texts)s::text[]) WITH ORDINALITY AS x(t, o) ORDER BY x.o",
        {"texts": texts},
    )
    return [list(r["toks"] or []) for r in cur.fetchall()]


def doc_freq(cur, corpus_key: str, tokenizer: str, as_of, tokens: list[str]) -> tuple[int, dict[str, int]]:
    """The number of provisions of a corpus in force on as_of, and for each token (as `text_tokens` gives it) the
    number whose heading path or body holds it, matched exactly as `token_search` matches it."""
    kind = backend(tokenizer)
    tokens = list(dict.fromkeys(tokens))
    table, alias = ("kb.search_text", "s") if kind == "pdb" else ("kb.search_doc", "d")
    live = f"""FROM {table} {alias} JOIN kb.provision p USING (provision_id) JOIN kb.versions_on(%(d)s) v USING (version_id)
               WHERE {alias}.corpus_key = %(c)s"""
    params: dict = {"c": corpus_key, "d": as_of}
    if kind != "pdb":
        live += " AND d.tokenizer = %(tok)s"  # a row made for an earlier tokenizer is not searched
        params["tok"] = tokenizer
    cur.execute(f"SELECT count(*) AS n {live}", params)
    n = cur.fetchone()["n"]
    if not tokens:
        return n, {}
    if kind != "pdb":
        # Tokens are already lexemes: quoted, they are matched as they are, not cut or stemmed again.
        cur.execute(
            f"""SELECT x.t, (SELECT count(*) {live} AND d.tsv @@ x.q::tsquery) AS df
                  FROM unnest(%(t)s::text[], %(q)s::text[]) AS x(t, q)""",
            {**params, "t": tokens, "q": [tokenize.quote(t) for t in tokens]},
        )
        return n, {r["t"]: r["df"] for r in cur.fetchall()}
    name = _pdb_name(tokenizer)
    out = {}
    for at in range(0, len(tokens), DF_CHUNK):  # one statement for many counts: fewer round trips
        chunk, cols = tokens[at : at + DF_CHUNK], []
        p = dict(params)
        for k, t in enumerate(chunk):
            cols.append(f"(SELECT count(*) {live} AND {_pdb_term(t, name, p, f'w{k}')}) AS c{k}")
        cur.execute("SELECT " + ", ".join(cols), p)
        row = cur.fetchone()
        out.update({t: row[f"c{k}"] for k, t in enumerate(chunk)})
    return n, out


def token_search(cur, corpus_key: str, tokenizer: str, token: str, as_of, limit: int) -> list[dict]:
    """Provisions of one corpus in force on as_of that hold one token as the index holds it (from `text_tokens`):
    not cut, stemmed or widened with synonyms again, so it matches what `doc_freq` counted. (provision_id, rank)."""
    params: dict = {"c": corpus_key, "d": as_of, "n": limit}
    if backend(tokenizer) == "pdb":
        cond = _pdb_term(token, _pdb_name(tokenizer), params)
        sql = f"""SELECT s.provision_id, pdb.score(s.provision_id) AS rank
                    FROM kb.search_text s JOIN kb.provision p USING (provision_id)
                    JOIN kb.versions_on(%(d)s) v USING (version_id)
                   WHERE s.corpus_key = %(c)s AND {cond}
                   ORDER BY rank DESC, s.provision_id LIMIT %(n)s"""
    else:
        params |= {"q": tokenize.quote(token), "tok": tokenizer}
        rank, bm25 = _rank(tokenizer, "%(q)s::tsquery", token, params)  # one token: ts_rank_cd, as measured
        sql = f"""SELECT d.provision_id, {rank} AS rank
                    FROM kb.search_doc d{bm25} JOIN kb.provision p ON p.provision_id = d.provision_id
                    JOIN kb.versions_on(%(d)s) v USING (version_id)
                   WHERE d.corpus_key = %(c)s AND d.tokenizer = %(tok)s AND d.tsv @@ %(q)s::tsquery
                   ORDER BY rank DESC, d.provision_id LIMIT %(n)s"""
    cur.execute(sql, params)
    return cur.fetchall()
