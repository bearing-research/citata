"""Export for the search-eval scorer: questions.tsv and gold.tsv in the format it already reads (and, last in
questions.tsv, the day the question is about: gold is for the versions in force that day), plus judgments.tsv, misses.tsv,
answers.tsv and outcomes.tsv (how a 搜条文 question went, and its comment). Testers appear by code, never by name. A
person reviews conflicts before anything here is treated as gold."""

from __future__ import annotations

import csv
import io
from collections import defaultdict

from citata_trial.config import TZ

FILES = ("questions.tsv", "gold.tsv", "judgments.tsv", "misses.tsv", "answers.tsv", "outcomes.tsv")


FLAG = {True: "1", False: "0", None: "-"}


def _flat(s: str | None) -> str:
    return " ".join((s or "").split())


def undated(citation: str) -> str:
    """KEY@DATE#PATH -> KEY#PATH, the form gold.tsv uses."""
    head, _, path = citation.partition("#")
    return f"{head.split('@', 1)[0]}#{path}"


def _tsv(rows: list[list]) -> str:
    out = io.StringIO()
    w = csv.writer(out, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    w.writerows(rows)
    return out.getvalue()


def export(conn) -> dict[str, str]:
    """The six files, name -> text. A question is exported once it is finished, has an answer rated or corrected, a
    judgement or a miss. Gold for a question: articles marked 能回答 or 引用正确, or named as the answer, less those marked
    不相关 in search, and less versions not in force on the question's day (引用不对 is about the citation, which may be misquoted, so it does not take an article out)."""
    qs = conn.execute(
        """SELECT q.*, t.code FROM trial.question q JOIN trial.tester t USING (tester_id)
            WHERE q.finished_at IS NOT NULL
               OR EXISTS (SELECT 1 FROM trial.answer a WHERE a.question_id = q.question_id
                           AND (a.rating IS NOT NULL OR a.correction IS NOT NULL))
               OR EXISTS (SELECT 1 FROM trial.judgment j WHERE j.question_id = q.question_id)
               OR EXISTS (SELECT 1 FROM trial.miss m WHERE m.question_id = q.question_id)
            ORDER BY q.question_id"""
    ).fetchall()
    ids = [q["question_id"] for q in qs]
    qid = {q["question_id"]: f"p{q['question_id']:04d}" for q in qs}
    code = {q["question_id"]: q["code"] for q in qs}
    queries = conn.execute("SELECT * FROM trial.query WHERE question_id = ANY(%s) ORDER BY query_id", (ids,)).fetchall()
    qtext = {r["query_id"]: r["text"] for r in queries}
    cut = {r["query_id"]: FLAG[r["truncated"]] for r in queries}  # 1: the search had more hits than it returned
    judgments = conn.execute(
        "SELECT * FROM trial.judgment WHERE question_id = ANY(%s) ORDER BY judgment_id", (ids,)
    ).fetchall()
    misses = conn.execute("SELECT * FROM trial.miss WHERE question_id = ANY(%s) ORDER BY miss_id", (ids,)).fetchall()
    answers = conn.execute(
        "SELECT * FROM trial.answer WHERE question_id = ANY(%s) AND status = 'done' ORDER BY answer_id", (ids,)
    ).fetchall()

    by_q: dict[int, list[str]] = defaultdict(list)
    for r in queries:
        by_q[r["question_id"]].append(_flat(r["text"]))
    questions = [["id", "question", "queries", "as_of"]] + [
        [
            qid[q["question_id"]],
            _flat(q["text"]),
            "|".join(dict.fromkeys(by_q[q["question_id"]])),
            q["as_of"].isoformat(),
        ]
        for q in qs
    ]

    good: dict[int, set[str]] = defaultdict(set)
    bad: dict[int, set[str]] = defaultdict(set)
    # a version not in force on the question's day may number its articles otherwise, so it names no gold
    elsewhen = {
        (a["answer_id"], c.get("citation")) for a in answers for c in a["citations"] if c.get("in_force") is False
    }
    for j in judgments:
        if j["kind"] == "cite" and (j["source_id"], j["citation"]) in elsewhen:
            continue
        if j["grade"] == 2:
            good[j["question_id"]].add(undated(j["citation"]))
        elif j["grade"] == 0 and j["kind"] == "hit":
            bad[j["question_id"]].add(undated(j["citation"]))
    for m in misses:
        if m["citation"] and m["in_force"] is not False:
            good[m["question_id"]].add(undated(m["citation"]))
    gold = [[qid[i], " ".join(sorted(good[i] - bad[i]))] for i in ids if good[i] - bad[i]]

    jrows = [["id", "query", "citation", "grade", "tester", "date", "truncated"]] + [
        [
            qid[j["question_id"]],
            _flat(qtext.get(j["source_id"], "")) if j["kind"] == "hit" else "answer",
            j["citation"],
            j["grade"],
            code[j["question_id"]],
            j["updated_at"].astimezone(TZ).date().isoformat(),  # the testers' day, not the server's
            cut.get(j["source_id"], "-") if j["kind"] == "hit" else "",
        ]
        for j in judgments
    ]
    mrows = [["id", "text", "citation"]] + [
        [qid[m["question_id"]], _flat(m["text"]), m["citation"] or ""] for m in misses
    ]
    model_q: dict[int, list[str]] = defaultdict(list)
    model_cut: dict[int, list[str]] = defaultdict(list)
    for r in queries:
        if r["answer_id"]:
            model_q[r["answer_id"]].append(_flat(r["text"]))
            model_cut[r["answer_id"]].append(cut[r["query_id"]])
    head = ["id", "model", "searches", "citations", "quotes_found", "read", "rating", "correction", "comment"]
    head += ["seconds", "requests", "input_tokens", "output_tokens", "cost_usd", "searches_truncated", "in_force"]
    arows = [head] + [
        [
            qid[a["question_id"]],
            a["model"],
            "|".join(model_q[a["answer_id"]]),
            " ".join(c.get("citation") or c.get("ref", "") for c in a["citations"]),
            " ".join({True: "1", False: "0"}.get(c.get("quote_found"), "-") for c in a["citations"]),
            " ".join({True: "1", False: "0"}.get(c.get("read"), "-") for c in a["citations"]),
            a["rating"] or "",
            _flat(a["correction"]),
            _flat(next(q["comment"] for q in qs if q["question_id"] == a["question_id"])),
            f"{(a['finished_at'] - (a['started_at'] or a['created_at'])).total_seconds():.1f}"
            if a["finished_at"]
            else "",
            *[(a["usage"] or {}).get(k, "") for k in ("requests", "input_tokens", "output_tokens", "cost")],
            " ".join(model_cut[a["answer_id"]]),  # one for each of searches, in order
            " ".join({True: "1", False: "0"}.get(c.get("in_force"), "-") for c in a["citations"]),
        ]
        for a in answers
    ]
    # how a 搜条文 question went, in the tester's own words: one row a question, whether or not it held a judgement
    orows = [["id", "outcome", "comment", "tester", "date"]] + [
        [
            qid[q["question_id"]],
            q["outcome"] or "",
            _flat(q["comment"]),
            q["code"],
            q["finished_at"].astimezone(TZ).date().isoformat(),
        ]
        for q in qs
        if q["outcome"] or q["comment"]
    ]
    return {
        "questions.tsv": _tsv(questions),
        "gold.tsv": _tsv(gold),
        "judgments.tsv": _tsv(jrows),
        "misses.tsv": _tsv(mrows),
        "answers.tsv": _tsv(arows),
        "outcomes.tsv": _tsv(orows),
    }
