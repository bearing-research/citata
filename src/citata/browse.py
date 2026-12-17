"""Browsing what a knowledge base holds, for the people who load and debug it: corpora, works, versions (drafts
included), provisions with the outline they sit in, the source file against its split, the pairing of two
versions' articles, links, and how a search cuts and matches a query.

Read only. Every view is written to kb.access_log (action `browse`), and corpus read rules apply as everywhere
else. Unlike the five tools it shows versions not yet confirmed, so it is offered only to the group named by
CITATA_BROWSE_GROUP ('all' for everyone signed in); unset, browsing is off.

The pages are in `citata.web`; this module only reads.
"""

from __future__ import annotations

import datetime as dt
import difflib
import os

from citata import lineage, objstore
from citata import search as fts
from citata.service import NotFound, Service, _citation, _d
from citata.split import normalise_newlines, split
from citata.tokenize import query_words


class BrowseOff(LookupError):
    """Browsing is not enabled in this deployment."""


class BrowseRefused(PermissionError):
    """This person may not browse."""


def check_allowed(groups: tuple[str, ...]) -> None:
    """Raise unless a session with these groups may browse (CITATA_BROWSE_GROUP)."""
    group = os.environ.get("CITATA_BROWSE_GROUP", "").strip()
    if not group:
        raise BrowseOff("browsing is off; set CITATA_BROWSE_GROUP to enable it")
    if group != "all" and group not in groups:
        raise BrowseRefused(f"browsing is open to the group {group!r} only")


def inline_diff(a: str, b: str) -> list[tuple[str, str]]:
    """Character-level differences of two texts: ('=', same), ('-', only in a), ('+', only in b), in order."""
    out: list[tuple[str, str]] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            out.append(("=", a[i1:i2]))
            continue
        if i2 > i1:
            out.append(("-", a[i1:i2]))
        if j2 > j1:
            out.append(("+", b[j1:j2]))
    return out


def outline(provisions: list[dict]) -> dict:
    """The heading tree of a version, built from its provisions' heading paths in reading order. A node has
    `title`, `count` (the provisions directly under it) and `items`, in reading order: each is `{"provision": p}`
    or `{"node": n}`. The root has no title. A heading that comes back after another one is a new node, as it is
    in the document."""
    root: dict = {"title": "", "count": 0, "items": []}
    stack = [root]  # the open nodes, root first
    for p in provisions:
        titles = [t for t in p["heading_path"].split(" / ") if t]
        depth = 0
        while depth < len(titles) and depth + 1 < len(stack) and stack[depth + 1]["title"] == titles[depth]:
            depth += 1
        del stack[depth + 1 :]
        for t in titles[depth:]:
            node: dict = {"title": t, "count": 0, "items": []}
            stack[-1]["items"].append({"node": node})
            stack.append(node)
        stack[-1]["items"].append({"provision": p})
        stack[-1]["count"] += 1
    return root


class Browser:
    def __init__(self, svc: Service):
        self.svc = svc
        self.conn = svc.conn
        self.s = svc.s

    def _log(self, page: str, **detail) -> None:
        self.svc.log("browse", {"page": page, **detail})

    def _corpus(self, key: str) -> dict:
        if key not in self.svc._readable():
            raise NotFound(f"no corpus {key!r} that this session may read")
        return self.conn.execute("SELECT * FROM kb.corpus WHERE corpus_key = %s", (key,)).fetchone()

    def _work(self, cite_key: str) -> dict:
        w = self.conn.execute(
            """SELECT w.*, c.splitter_profile, c.tokenizer, c.language, c.has_effective_dates, c.needs_confirmation
                 FROM kb.work w JOIN kb.corpus c USING (corpus_key) WHERE w.cite_key = %s AND w.corpus_key = ANY(%s)""",
            (cite_key, self.svc._readable()),
        ).fetchone()
        if w is None:
            raise NotFound(f"no work {cite_key!r} in the corpora this session may read")
        return w | {k: v for k, v in self.svc.work_named(w["work_id"]).items() if k in ("title", "doc_number")}

    def _versions(self, w: dict) -> list[dict]:
        """Every version of a work, drafts included, oldest first, each with `live` and `status`."""
        rows = self.conn.execute(
            f"""SELECT v.*, (v.confirmed_at IS NOT NULL OR NOT %(nc)s) AS live,
                      (SELECT version_date FROM kb.version r WHERE r.version_id = v.replaces_version_id) AS replaces,
                      (SELECT count(*) FROM kb.provision p WHERE p.version_id = v.version_id) AS provisions,
                      (SELECT count(*) FROM kb.provision p WHERE p.version_id = v.version_id
                          AND {self._indexed("%(tok)s")}) AS indexed
                 FROM kb.version v WHERE v.work_id = %(w)s ORDER BY v.version_date""",
            {"nc": w["needs_confirmation"], "w": w["work_id"], "tok": w["tokenizer"]},
        ).fetchall()
        for v in rows:
            v["status"] = self.svc._status(w, v, self.s.as_of) if v["live"] else "draft (not confirmed)"
            v["cite_key"] = w["cite_key"]
        return rows

    def _version(self, w: dict, version_date: dt.date) -> dict:
        v = next((v for v in self._versions(w) if v["version_date"] == version_date), None)
        if v is None:
            raise NotFound(f"{w['cite_key']} has no version dated {version_date}")
        return v

    def _indexed(self, tokenizer: str) -> str:
        """SQL: is provision `p` in the index its corpus searches? `tokenizer` is an SQL expression for the
        corpus's tokenizer. A row left in the other index, or made for an earlier tokenizer, does not count."""
        has = self.conn.execute(
            "SELECT to_regclass('kb.search_text') IS NOT NULL AS pdb, to_regclass('kb.search_bm25') IS NOT NULL AS bm25"
        ).fetchone()
        pdb = "EXISTS (SELECT 1 FROM kb.search_text s WHERE s.provision_id = p.provision_id)" if has["pdb"] else "false"
        # bm25:<name> finds a provision in kb.search_doc and ranks its copy in kb.search_bm25: it needs both
        bm25 = (
            f"""EXISTS (SELECT 1 FROM kb.search_bm25 b
                          WHERE b.provision_id = p.provision_id AND b.tokenizer = {tokenizer})"""
            if has["bm25"]
            else "false"
        )
        doc = f"""EXISTS (SELECT 1 FROM kb.search_doc d
                           WHERE d.provision_id = p.provision_id AND d.tokenizer = {tokenizer})"""
        return f"""(CASE WHEN starts_with({tokenizer}, 'pdb:') THEN {pdb}
                         WHEN starts_with({tokenizer}, 'bm25:') THEN {doc} AND {bm25}
                         ELSE {doc} END)"""

    def _index_problem(self, tokenizer: str) -> str | None:
        """Why this database cannot search a corpus with this tokenizer, or None if it can."""
        if tokenizer in fts.known_tokenizers(self.conn.cursor()):
            return None
        return f"this database has no index for the tokenizer {tokenizer!r}; searches of the corpus find nothing"

    def _provisions(self, version_id: int, tokenizer: str) -> list[dict]:
        return self.conn.execute(
            f"""SELECT p.*,
                      (SELECT count(*) FROM kb.asset a WHERE a.provision_id = p.provision_id) AS assets,
                      (SELECT count(*) FROM kb.relation r
                        WHERE p.provision_id IN (r.from_provision_id, r.to_provision_id)) AS relations,
                      (SELECT count(*) FROM kb.external_link l WHERE l.provision_id = p.provision_id) AS links,
                      {self._indexed("%(tok)s")} AS indexed
                 FROM kb.provision p WHERE p.version_id = %(v)s ORDER BY p.ordinal""",
            {"v": version_id, "tok": tokenizer},
        ).fetchall()

    # ------------------------------------------------------------------------------------------------- pages
    def corpora(self) -> list[dict]:
        self._log("corpora")
        return self.conn.execute(
            f"""SELECT c.*,
                      (SELECT count(*) FROM kb.work w WHERE w.corpus_key = c.corpus_key) AS works,
                      (SELECT count(*) FROM kb.version v JOIN kb.work w USING (work_id)
                        WHERE w.corpus_key = c.corpus_key) AS versions,
                      (SELECT count(*) FROM kb.version v JOIN kb.work w USING (work_id)
                        WHERE w.corpus_key = c.corpus_key AND v.confirmed_at IS NULL AND c.needs_confirmation)
                          AS drafts,
                      (SELECT count(*) FROM kb.provision p JOIN kb.version v USING (version_id)
                         JOIN kb.work w USING (work_id) WHERE w.corpus_key = c.corpus_key) AS provisions,
                      (SELECT count(*) FROM kb.provision p JOIN kb.version v USING (version_id)
                         JOIN kb.work w USING (work_id)
                        WHERE w.corpus_key = c.corpus_key AND {self._indexed("c.tokenizer")}) AS indexed,
                      (SELECT count(*) FROM kb.synonym s WHERE s.corpus_key = c.corpus_key) AS synonyms
                 FROM kb.corpus c WHERE c.corpus_key = ANY(%s) ORDER BY c.corpus_key""",
            (self.svc._readable(),),
        ).fetchall()

    def corpus(self, key: str) -> dict:
        c = self._corpus(key)
        self._log("corpus", corpus=key)
        works = self.conn.execute(
            """SELECT w.*,
                      (SELECT count(*) FROM kb.version v WHERE v.work_id = w.work_id) AS versions,
                      (SELECT count(*) FROM kb.version v WHERE v.work_id = w.work_id AND v.confirmed_at IS NULL
                          AND %(nc)s) AS drafts,
                      (SELECT max(version_date) FROM kb.version v WHERE v.work_id = w.work_id) AS latest,
                      o.version_date AS in_force
                 FROM kb.work w LEFT JOIN kb.versions_on(%(d)s) o ON o.work_id = w.work_id
                WHERE w.corpus_key = %(c)s ORDER BY w.cite_key""",
            {"c": key, "d": self.s.as_of, "nc": c["needs_confirmation"]},
        ).fetchall()
        named = {n["work_id"]: n for n in self.svc.works_named([key])}
        for w in works:
            w.update({k: named[w["work_id"]][k] for k in ("title", "doc_number")})
        synonyms = self.conn.execute(
            "SELECT term, equivalent, added_by, added_at FROM kb.synonym WHERE corpus_key = %s ORDER BY term, equivalent",
            (key,),
        ).fetchall()
        return {"corpus": c, "works": works, "synonyms": synonyms}

    def work(self, cite_key: str) -> dict:
        w = self._work(cite_key)
        self._log("work", work=cite_key)
        versions = self._versions(w)
        for prev, cur in zip(versions, versions[1:], strict=False):
            ch = self.svc._matching(prev, cur).changes()
            cur["changes"] = {k: len(v) for k, v in ch.items()}
        relations = self.conn.execute(
            """SELECT r.kind, 'outgoing' AS direction, t.cite_key AS other, t.work_id FROM kb.relation r
                 JOIN kb.work t ON t.work_id = r.to_work_id WHERE r.from_work_id = %(w)s AND t.corpus_key = ANY(%(r)s)
               UNION ALL
               SELECT r.kind, 'incoming', f.cite_key, f.work_id FROM kb.relation r
                 JOIN kb.work f ON f.work_id = r.from_work_id WHERE r.to_work_id = %(w)s AND f.corpus_key = ANY(%(r)s)""",
            {"w": w["work_id"], "r": self.svc._readable()},
        ).fetchall()
        for r in relations:
            r["title"] = self.svc.work_named(r["work_id"])["title"]
        return {"work": w, "versions": versions, "relations": relations}

    def version(self, cite_key: str, version_date: dt.date) -> dict:
        """A version with its provisions, its outline, and its source file split again by the corpus's profile,
        compared with what was stored."""
        w = self._work(cite_key)
        v = self._version(w, version_date)
        self._log("version", version=f"{cite_key}@{version_date}")
        provisions = self._provisions(v["version_id"], w["tokenizer"])
        problem = self._index_problem(w["tokenizer"])
        for p in provisions:
            p["citation"] = _citation({**w, **v, "path": p["path"]})
            p["limit"] = (
                None if problem else fts.phrase_limit(w["tokenizer"], p["heading_path"], p["body"], w["language"])
            )
        out = {
            "work": w,
            "version": v,
            "provisions": provisions,
            "outline": outline(provisions),
            "index_problem": problem,
        }
        try:
            data = objstore.get(v["source_hash"])
        except objstore.ObjectError as e:
            out["source_problem"] = str(e)
            return out
        try:
            text = normalise_newlines(data.decode("utf-8-sig"))
        except UnicodeDecodeError:
            out["source_problem"] = f"the original file ({v['source_type']}) is not UTF-8 text"
            return out
        result = split(text, w["splitter_profile"])
        stored = {p["path"]: p for p in provisions}
        resplit = {s.path: s for s in result.provisions}
        differences = [f"{path}: stored, but the profile no longer cuts it" for path in stored if path not in resplit]
        differences += [f"{path}: cut by the profile now, but not stored" for path in resplit if path not in stored]
        for path, s in resplit.items():
            p = stored.get(path)
            if p is None:
                continue
            if p["body_hash"] != s.body_hash:
                differences.append(f"{path}: the stored text differs from the text the profile cuts now")
            elif p["wording_hash"] != s.wording_hash or p["number"] != s.number:
                differences.append(f"{path}: the profile now gives another label or number (pairing uses them)")
            elif p["heading_path"] != s.heading_path:
                differences.append(f"{path}: heading path is now {s.heading_path!r}")
        out["source"] = {
            "segments": [
                {"kind": s.kind, "path": s.path, "heading_path": s.heading_path, "label": s.label, "raw": s.raw}
                for s in result.segments
            ],
            "problems": result.problems,
            "differences": differences,
            "chars": len(text),
        }
        return out

    def source(self, cite_key: str, version_date: dt.date) -> dict:
        """The original file of any version, drafts included, checked against its hash (as `Service.source`)."""
        w = self._work(cite_key)
        v = self._version(w, version_date)
        citation = f"{cite_key}@{v['version_date']}"
        data = objstore.get(v["source_hash"])
        self._log("source", version=citation)
        suffix = {"text/plain": ".txt", "text/markdown": ".md"}.get(v["source_type"], "")
        return {
            "citation": citation,
            "filename": f"{citation}{suffix}",
            "media_type": v["source_type"],
            "hash": v["source_hash"],
            "data": data,
        }

    def provision(self, provision_id: int) -> dict:
        p = self.conn.execute(
            """SELECT p.*, v.version_date, w.cite_key FROM kb.provision p JOIN kb.version v USING (version_id)
                 JOIN kb.work w USING (work_id) WHERE p.provision_id = %s AND w.corpus_key = ANY(%s)""",
            (provision_id, self.svc._readable()),
        ).fetchone()
        if p is None:
            raise NotFound(f"no provision {provision_id} in the corpora this session may read")
        w = self._work(p["cite_key"])
        versions = self._versions(w)
        v = next(x for x in versions if x["version_id"] == p["version_id"])
        self._log("provision", provision_id=provision_id)
        readable = self.svc._readable()
        neighbours = self.conn.execute(
            """SELECT provision_id, path, ordinal FROM kb.provision
                WHERE version_id = %s AND ordinal IN (%s, %s) ORDER BY ordinal""",
            (p["version_id"], p["ordinal"] - 1, p["ordinal"] + 1),
        ).fetchall()
        relations = []
        for r in self.conn.execute(
            """SELECT r.kind, CASE WHEN r.from_provision_id = %(p)s THEN 'outgoing' ELSE 'incoming' END AS direction,
                      CASE WHEN r.from_provision_id = %(p)s THEN r.to_work_id ELSE r.from_work_id END AS ow,
                      CASE WHEN r.from_provision_id = %(p)s THEN r.to_provision_id ELSE r.from_provision_id END AS op
                 FROM kb.relation r WHERE %(p)s IN (r.from_provision_id, r.to_provision_id)
                ORDER BY r.relation_id""",
            {"p": provision_id},
        ).fetchall():
            other = self._other(r["ow"], r["op"], readable)
            if other:
                relations.append({"kind": r["kind"], "direction": r["direction"], **other})
        links = self.conn.execute(
            """SELECT system, object_kind, object_id, added_by, added_at FROM kb.external_link
                WHERE provision_id = %s ORDER BY system, object_kind, object_id""",
            (provision_id,),
        ).fetchall()
        # The same article in the work's other versions, as the pairing finds it.
        elsewhere = []
        for o in versions:
            if o["version_id"] == v["version_id"]:
                continue
            older = o["version_date"] < v["version_date"]
            m = self.svc._matching(o, v) if older else self.svc._matching(v, o)
            pair = next((x for x in m.pairs if x.new == p["path"]), None) if older else m.new_of(p["path"])
            path = (pair.old if older else pair.new) if pair else None
            q = None
            if path:
                q = self.conn.execute(
                    "SELECT provision_id, body, number FROM kb.provision WHERE version_id = %s AND path = %s",
                    (o["version_id"], path),
                ).fetchone()
            elsewhere.append(
                {
                    "version": o,
                    "path": path,
                    "provision_id": q["provision_id"] if q else None,
                    "wording_changed": pair.wording_changed if pair else None,
                    "step": pair.step if pair else None,
                    "similarity": lineage.similarity(p, q) if q else None,
                }
            )
        assets = self.conn.execute(
            "SELECT kind, ordinal, caption, content, object_hash FROM kb.asset WHERE provision_id = %s ORDER BY ordinal",
            (provision_id,),
        ).fetchall()
        problem = self._index_problem(w["tokenizer"])
        return {
            "work": w,
            "version": v,
            "provision": p,
            "citation": _citation({**w, **v, "path": p["path"]}),
            "wording": lineage.wording(p),
            "assets": assets,
            "neighbours": neighbours,
            "relations": relations,
            "links": links,
            "elsewhere": elsewhere,
            "index_problem": problem,
            "index": None if problem else fts.indexed(self.conn.cursor(), w["tokenizer"], provision_id),
            "limit": None if problem else fts.phrase_limit(w["tokenizer"], p["heading_path"], p["body"], w["language"]),
        }

    def _other(self, work_id: int | None, provision_id: int | None, readable: list[str]) -> dict | None:
        if provision_id:
            r = self.conn.execute(
                """SELECT p.provision_id, p.path, v.version_date, w.cite_key, v.title, w.corpus_key
                     FROM kb.provision p JOIN kb.version v USING (version_id) JOIN kb.work w USING (work_id)
                    WHERE p.provision_id = %s""",
                (provision_id,),
            ).fetchone()
            if r is None or r["corpus_key"] not in readable:
                return None
            return {"target": _citation(r), "title": r["title"], "provision_id": r["provision_id"]}
        r = self.svc.work_named(work_id) if work_id else None
        if r is None or r["corpus_key"] not in readable:
            return None
        return {"target": r["cite_key"], "title": r["title"], "work": r["cite_key"]}

    def diff(self, cite_key: str, old_date: dt.date, new_date: dt.date) -> dict:
        """How the articles of two versions pair up (`citata.lineage`), with the differences in wording."""
        w = self._work(cite_key)
        old, new = self._version(w, old_date), self._version(w, new_date)
        if old["version_date"] >= new["version_date"]:
            raise NotFound("the first version must be the older one")
        self._log("diff", work=cite_key, old=_d(old_date), new=_d(new_date))
        rows = {}
        for v in (old, new):
            rows[v["version_id"]] = {
                r["path"]: r
                for r in self.conn.execute(
                    "SELECT provision_id, path, number, body, ordinal FROM kb.provision WHERE version_id = %s",
                    (v["version_id"],),
                ).fetchall()
            }
        o_rows, n_rows = rows[old["version_id"]], rows[new["version_id"]]
        m = self.svc._matching(old, new)
        pairs = []
        for pr in m.pairs:
            a, b = o_rows[pr.old], n_rows[pr.new]
            kind = (
                ("changed" if pr.wording_changed else "unchanged")
                if pr.old == pr.new
                else ("moved and changed" if pr.wording_changed else "moved")
            )
            pairs.append(
                {
                    "old": a,
                    "new": b,
                    "kind": kind,
                    "step": pr.step,
                    "similarity": lineage.similarity(a, b) if pr.wording_changed else 1.0,
                    "diff": inline_diff(lineage.wording(a), lineage.wording(b)) if pr.wording_changed else None,
                }
            )
        counts = {
            k: sum(1 for p in pairs if p["kind"] == k) for k in ("unchanged", "changed", "moved", "moved and changed")
        }
        return {
            "work": w,
            "old": old,
            "new": new,
            "pairs": pairs,
            "removed": [o_rows[x] for x in m.removed],
            "added": [n_rows[x] for x in m.added],
            "counts": {**counts, "removed": len(m.removed), "added": len(m.added)},
        }

    def explain(self, query: str, corpus: str | None, provision_id: int | None, limit: int = 20) -> dict:
        """A search taken apart, for each corpus it covers: the words and their synonyms, how each is cut, the
        SQL that runs, and the hits with their ranks. With a provision: for each word, whether that provision
        matches it, and what the index holds for it, to see why it is or is not found."""
        readable = self.svc._readable()
        if corpus and corpus not in readable:
            raise NotFound(f"no corpus {corpus!r} that this session may read")
        target = self.provision(provision_id) if provision_id else None
        self._log("explain", query=query, corpus=corpus, provision_id=provision_id, as_of=_d(self.s.as_of))
        if not query:  # the empty form
            return {"query": "", "corpus": corpus, "limit": limit, "target": target, "corpora": []}
        corpora = [corpus] if corpus else readable
        if target:  # the provision's own corpus, whatever else was chosen
            own = target["work"]["corpus_key"]
            corpora = [own] if not corpus else list(dict.fromkeys([own, *corpora]))
        cur = self.conn.cursor()
        out = []
        for ck in corpora:
            c = self._corpus(ck)
            entry: dict = {"corpus": c}
            problem = self._index_problem(c["tokenizer"])
            if problem:  # nothing below can run: there is no index to ask
                entry["problem"] = problem
                out.append(entry)
                continue
            try:
                # The full-text step of search_provisions, as it runs by default: every word, then every word with synonyms
                # inside compound words, then any word, each only if the one before finds nothing. The provisions
                # it puts before these (cited, or found by a name or a title) are not explained.
                for mode, compounds in (("all", False), ("all", True), ("any", False)):
                    terms, sql, params = fts.plan(
                        cur, ck, c["tokenizer"], query, self.s.as_of, {}, limit, mode, compounds
                    )
                    if sql is None or cur.execute(sql, params).fetchall():
                        break
                entry["match_mode"] = mode
                entry["compounds"] = compounds
                typed = query_words(query)  # as typed; terms are normalised (citata.normalize), one per word
                entry["terms"] = [
                    {
                        "word": typed[i],
                        "alternatives": [{"text": a, **fts.query_tokens(cur, c["tokenizer"], a)} for a in alts],
                    }
                    for i, alts in enumerate(terms)
                ]
            except fts.UnknownTokenizer as e:
                entry["problem"] = str(e)
                out.append(entry)
                continue
            entry["sql"] = sql
            entry["params"] = {k: str(v) for k, v in (params or {}).items()}
            hits = []
            if sql is not None:
                cur.execute(sql, params)
                for rank, r in enumerate(cur.fetchall(), 1):
                    h = self.svc._hit(r["provision_id"], typed, "full_text", r["rank"])
                    hits.append({"position": rank, "provision_id": r["provision_id"], **h})
            entry["hits"] = hits
            if target and target["work"]["corpus_key"] == ck:
                pid = target["provision"]["provision_id"]
                matched = [
                    [{"text": a, "matches": fts.matches(cur, c["tokenizer"], pid, a)} for a in alts] for alts in terms
                ]
                words = [{"word": typed[i], "alternatives": alts} for i, alts in enumerate(matched)]
                entry["target"] = {
                    "position": next((h["position"] for h in hits if h["provision_id"] == pid), None),
                    "in_force": self.svc._in_force(target["version"], self.s.as_of)
                    if target["version"]["live"]
                    else False,
                    "words": words,
                }
                # A word matches if one of its alternatives does; None is a word with nothing to search, which a
                # search leaves out, or a provision that is not indexed.
                entry["target"]["indexed"] = fts.indexed(cur, c["tokenizer"], pid) is not None
                entry["target"]["missing"] = [
                    typed[i]
                    for i, alts in enumerate(matched)
                    if not any(a["matches"] for a in alts) and any(a["matches"] is False for a in alts)
                ]
            out.append(entry)
        return {"query": query, "corpus": corpus, "limit": limit, "target": target, "corpora": out}
