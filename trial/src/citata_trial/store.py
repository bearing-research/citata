"""Questions, searches, answers, judgements and misses in the trial database. Every function that takes a
question id also takes the tester, and touches nothing of another tester's; only feedback(), for admins, reads
everyone's."""

from __future__ import annotations

import datetime as dt

from psycopg.types.json import Jsonb

from citata_trial.config import TZ

# Codes, as forms post them; testers read them in their language (i18n: grade.<kind>.<code>, rating.*, outcome.*).
GRADES = {"hit": {"yes": 2, "partial": 1, "no": 0}, "cite": {"right": 2, "wrong": 0}}
RATINGS = ("right", "partial", "wrong")
OUTCOMES = ("found", "partial", "none")
FEEDBACK_LIMIT = 50  # questions in the admin page's list


class Refused(Exception):
    """A write that does not fit the question: not the tester's, or about something it does not hold."""


def new_question(conn, tester_id: int, text: str, mode: str, as_of: dt.date, other_day: bool = False) -> int:
    return conn.execute(
        "INSERT INTO trial.question (tester_id, text, mode, as_of, other_day) VALUES (%s, %s, %s, %s, %s) "
        "RETURNING question_id",
        (tester_id, text, mode, as_of, other_day),
    ).fetchone()["question_id"]


def question(conn, question_id: int, tester_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM trial.question WHERE question_id = %s AND tester_id = %s", (question_id, tester_id)
    ).fetchone()
    if row is None:
        raise Refused("no such question for this tester")
    return row


def add_query(
    conn,
    question_id: int,
    text: str,
    source: str,
    hits: list[dict],
    match_mode: str | None,
    answer_id: int | None = None,
    truncated: bool | None = None,
) -> int:
    """Store one search and its hits; truncated: more hits exist than these (None: not known)."""
    return conn.execute(
        """INSERT INTO trial.query (question_id, answer_id, text, source, match_mode, hits, truncated)
           VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING query_id""",
        (question_id, answer_id, text, source, match_mode, Jsonb(hits), truncated),
    ).fetchone()["query_id"]


def queries(conn, question_id: int, source: str) -> list[dict]:
    return conn.execute(
        "SELECT * FROM trial.query WHERE question_id = %s AND source = %s ORDER BY query_id",
        (question_id, source),
    ).fetchall()


def asked_today(conn, tester_id: int) -> int:
    return conn.execute(
        """SELECT count(*) AS n FROM trial.answer a JOIN trial.question q USING (question_id)
            WHERE q.tester_id = %s AND a.status <> 'failed'
              AND (a.created_at AT TIME ZONE %s)::date = (now() AT TIME ZONE %s)::date""",
        (tester_id, str(TZ), str(TZ)),
    ).fetchone()["n"]


def new_answer(conn, question_id: int, prompt: str, model: str) -> int:
    return conn.execute(
        "INSERT INTO trial.answer (question_id, prompt, model) VALUES (%s, %s, %s) RETURNING answer_id",
        (question_id, prompt, model),
    ).fetchone()["answer_id"]


class Busy(Exception):
    """The question's previous answer is still running."""


def new_answer_within(conn, tester_id: int, question_id: int, prompt: str, model: str, limit: int) -> int | None:
    """A new running answer, unless the tester has had `limit` today (failed ones do not count; returns None) or the
    question's last answer is still running (raises Busy). The checks and the insert hold a per-tester lock, so two
    requests at once cannot both pass."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (0x7472, tester_id))
        running = conn.execute(
            "SELECT 1 FROM trial.answer WHERE question_id = %s AND status = 'running'", (question_id,)
        ).fetchone()
        if running:
            raise Busy(question_id)
        if asked_today(conn, tester_id) >= limit:
            return None
        return new_answer(conn, question_id, prompt, model)


def answers(conn, question_id: int) -> list[dict]:
    """The question's answers, oldest first, each with elapsed: seconds from its turn to its finish (to now while
    running; 0 while it waits for its turn; from when it was asked for answers made before turns were recorded)."""
    return conn.execute(
        """SELECT *, extract(epoch FROM coalesce(finished_at, now())
                     - coalesce(started_at, CASE WHEN finished_at IS NULL THEN now() ELSE created_at END))::float
                     AS elapsed
             FROM trial.answer WHERE question_id = %s ORDER BY answer_id""",
        (question_id,),
    ).fetchall()


def answer_status(conn, answer_id: int, tester_id: int) -> dict:
    row = conn.execute(
        """SELECT a.answer_id, a.status, a.steps, a.usage,
                  extract(epoch FROM coalesce(a.finished_at, now())
                          - coalesce(a.started_at, CASE WHEN a.finished_at IS NULL THEN now() ELSE a.created_at END))::float
                    AS elapsed
             FROM trial.answer a JOIN trial.question q USING (question_id)
            WHERE a.answer_id = %s AND q.tester_id = %s""",
        (answer_id, tester_id),
    ).fetchone()
    if row is None:
        raise Refused("no such answer for this tester")
    return row


def add_step(conn, answer_id: int, step: dict) -> None:
    conn.execute("UPDATE trial.answer SET steps = steps || %s WHERE answer_id = %s", (Jsonb([step]), answer_id))


def start_answer(conn, answer_id: int) -> None:
    """The answer has its turn: its time counts from now."""
    conn.execute("UPDATE trial.answer SET started_at = now() WHERE answer_id = %s", (answer_id,))


def set_usage(conn, answer_id: int, usage: dict, model: str | None = None) -> None:
    """What a running answer has used so far; model, the name the provider reported, replaces the configured one."""
    conn.execute(
        "UPDATE trial.answer SET usage = %s, model = coalesce(%s, model) WHERE answer_id = %s",
        (Jsonb(usage), model, answer_id),
    )


def finish_answer(
    conn,
    answer_id: int,
    text: str,
    citations: list[dict],
    messages: list,
    usage: dict | None = None,
    model: str | None = None,
) -> None:
    """Store a finished answer; model, the name the provider reported, replaces the configured name it started with."""
    conn.execute(
        """UPDATE trial.answer SET status = 'done', text = %s, citations = %s, messages = %s,
                  usage = coalesce(%s, usage), model = coalesce(%s, model), finished_at = now()
            WHERE answer_id = %s""",
        (text, Jsonb(citations), Jsonb(messages), Jsonb(usage) if usage is not None else None, model, answer_id),
    )


def fail_answer(conn, answer_id: int, error: str) -> None:
    conn.execute(
        "UPDATE trial.answer SET status = 'failed', error = %s, finished_at = now() WHERE answer_id = %s",
        (error[:2000], answer_id),
    )


def fail_stale(conn) -> int:
    """Answers left running when the app stopped will never finish."""
    return conn.execute(
        "UPDATE trial.answer SET status = 'failed', error = 'app restarted', finished_at = now() "
        "WHERE status = 'running'"
    ).rowcount


def last_messages(conn, question_id: int) -> list | None:
    row = conn.execute(
        """SELECT messages FROM trial.answer WHERE question_id = %s AND status = 'done'
            ORDER BY answer_id DESC LIMIT 1""",
        (question_id,),
    ).fetchone()
    return row["messages"] if row else None


def judgments(conn, question_id: int) -> dict[tuple[str, int, str], int]:
    rows = conn.execute(
        "SELECT kind, source_id, citation, grade FROM trial.judgment WHERE question_id = %s", (question_id,)
    ).fetchall()
    return {(r["kind"], r["source_id"], r["citation"]): r["grade"] for r in rows}


def judge(
    conn, question_id: int, tester_id: int, kind: str, source_id: int, citation: str, label: str | None
) -> int | None:
    """Set, change or (label None) clear one judgement. The citation must be one the source showed the tester."""
    question(conn, question_id, tester_id)
    if kind not in GRADES or (label is not None and label not in GRADES[kind]):
        raise Refused("unknown judgement")
    if kind == "hit":
        row = conn.execute(
            "SELECT hits FROM trial.query WHERE query_id = %s AND question_id = %s", (source_id, question_id)
        ).fetchone()
        shown = [h["citation"] if isinstance(h, dict) else h for h in row["hits"]] if row else []
    else:
        row = conn.execute(
            "SELECT citations FROM trial.answer WHERE answer_id = %s AND question_id = %s AND status = 'done'",
            (source_id, question_id),
        ).fetchone()
        shown = [c.get("citation") for c in row["citations"]] if row else []
    if citation not in shown:
        raise Refused("that citation was not shown for this question")
    if label is None:
        conn.execute(
            "DELETE FROM trial.judgment WHERE kind = %s AND source_id = %s AND citation = %s",
            (kind, source_id, citation),
        )
        return None
    grade = GRADES[kind][label]
    conn.execute(
        """INSERT INTO trial.judgment (question_id, kind, source_id, citation, grade) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (kind, source_id, citation) DO UPDATE SET grade = EXCLUDED.grade, updated_at = now()""",
        (question_id, kind, source_id, citation, grade),
    )
    return grade


def rate(conn, answer_id: int, tester_id: int, label: str | None, correction: str) -> int:
    """Rate a finished answer of the tester's; returns the answer's question id."""
    if label is not None and label not in RATINGS:
        raise Refused("unknown rating")
    row = conn.execute(
        """UPDATE trial.answer a SET rating = %s, correction = nullif(%s, ''), rated_at = now()
             FROM trial.question q
            WHERE a.answer_id = %s AND q.question_id = a.question_id AND q.tester_id = %s AND a.status = 'done'
        RETURNING a.question_id""",
        (label or None, correction.strip()[:2000], answer_id, tester_id),
    ).fetchone()
    if row is None:
        raise Refused("no such answer for this tester")
    return row["question_id"]


def add_miss(conn, question_id: int, tester_id: int, text: str, citation: str | None, in_force: bool | None) -> None:
    question(conn, question_id, tester_id)
    conn.execute(
        "INSERT INTO trial.miss (question_id, text, citation, in_force) VALUES (%s, %s, %s, %s)",
        (question_id, text, citation, in_force),
    )


def remove_miss(conn, miss_id: int, tester_id: int) -> None:
    n = conn.execute(
        """DELETE FROM trial.miss m USING trial.question q
            WHERE m.miss_id = %s AND q.question_id = m.question_id AND q.tester_id = %s""",
        (miss_id, tester_id),
    ).rowcount
    if n != 1:
        raise Refused("no such note for this tester")


def misses(conn, question_id: int) -> list[dict]:
    return conn.execute("SELECT * FROM trial.miss WHERE question_id = %s ORDER BY miss_id", (question_id,)).fetchall()


def finish(conn, question_id: int, tester_id: int, label: str | None, comment: str) -> None:
    if label is not None and label not in OUTCOMES:
        raise Refused("unknown outcome")
    question(conn, question_id, tester_id)
    conn.execute(
        """UPDATE trial.question SET outcome = %s, comment = nullif(%s, ''), finished_at = now()
            WHERE question_id = %s""",
        (label or None, comment.strip()[:2000], question_id),
    )


def mine(conn, tester_id: int, limit: int = 50) -> list[dict]:
    return conn.execute(
        """SELECT q.*, (SELECT count(*) FROM trial.judgment j WHERE j.question_id = q.question_id) AS judged
             FROM trial.question q WHERE q.tester_id = %s ORDER BY q.question_id DESC LIMIT %s""",
        (tester_id, limit),
    ).fetchall()


def feedback(conn, limit: int = FEEDBACK_LIMIT) -> list[dict]:
    """What testers wrote or rated, for the admin page: the questions (of every tester) that have an outcome, a
    comment, an answer rated or corrected, or a note of where the answer is, the latest feedback first, whenever the
    question was asked (said_at: when it was last given). Testers by code, as in the export."""
    return conn.execute(
        """SELECT q.question_id, q.text, q.mode, q.outcome, q.comment, t.code, a.rated, m.notes,
                  coalesce(greatest(q.finished_at, a.at, m.at), q.created_at) AS said_at
             FROM trial.question q JOIN trial.tester t USING (tester_id)
             LEFT JOIN LATERAL (
                  SELECT jsonb_agg(jsonb_build_object('prompt', prompt, 'rating', rating, 'correction', correction)
                                   ORDER BY answer_id) AS rated, max(rated_at) AS at
                    FROM trial.answer
                   WHERE question_id = q.question_id AND (rating IS NOT NULL OR correction IS NOT NULL)) a ON true
             LEFT JOIN LATERAL (
                  SELECT jsonb_agg(jsonb_build_object('text', text, 'citation', citation) ORDER BY miss_id) AS notes,
                         max(created_at) AS at
                    FROM trial.miss WHERE question_id = q.question_id) m ON true
            WHERE q.outcome IS NOT NULL OR q.comment IS NOT NULL OR a.rated IS NOT NULL OR m.notes IS NOT NULL
            ORDER BY said_at DESC, q.question_id DESC LIMIT %s""",
        (limit,),
    ).fetchall()
