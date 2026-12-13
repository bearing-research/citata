"""Testers, invite links and sign-in. An invite is a one-time code in a link; opening it starts a 30-day session
in a cookie. Only hashes of codes and session tokens are stored."""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets

INVITE_DAYS = 14
SESSION_DAYS = 30
COOKIE = "trial_session"


class AuthError(Exception):
    """An invite or session that does not work: unknown, used, expired, or the tester is switched off."""


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def add_tester(conn, name: str, is_admin: bool = False) -> dict:
    """A new tester with the next free code (t01, t02, ...)."""
    with conn.transaction():
        conn.execute("LOCK TABLE trial.tester IN SHARE ROW EXCLUSIVE MODE")
        n = conn.execute("SELECT coalesce(max(substr(code, 2)::int), 0) + 1 AS n FROM trial.tester").fetchone()["n"]
        return conn.execute(
            "INSERT INTO trial.tester (code, name, is_admin) VALUES (%s, %s, %s) RETURNING *",
            (f"t{n:02d}", name.strip(), is_admin),
        ).fetchone()


def invite(conn, tester_id: int) -> str:
    """A new one-time invite code for a tester. Earlier unused codes of the tester stop working."""
    code = secrets.token_urlsafe(18)
    with conn.transaction():
        conn.execute(
            "UPDATE trial.invite SET expires_at = now() WHERE tester_id = %s AND used_at IS NULL AND expires_at > now()",
            (tester_id,),
        )
        conn.execute(
            "INSERT INTO trial.invite (code_hash, tester_id, expires_at) VALUES (%s, %s, now() + %s)",
            (_hash(code), tester_id, dt.timedelta(days=INVITE_DAYS)),
        )
    return code


def redeem(conn, code: str) -> str:
    """Use an invite code once; returns a new session token for the cookie."""
    with conn.transaction():
        row = conn.execute(
            """UPDATE trial.invite i SET used_at = now()
                 FROM trial.tester t
                WHERE i.code_hash = %s AND i.used_at IS NULL AND i.expires_at > now()
                  AND t.tester_id = i.tester_id AND t.active
            RETURNING i.tester_id""",
            (_hash(code),),
        ).fetchone()
        if row is None:
            raise AuthError("invite unknown, used or expired")
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO trial.login (token_hash, tester_id, expires_at) VALUES (%s, %s, now() + %s)",
            (_hash(token), row["tester_id"], dt.timedelta(days=SESSION_DAYS)),
        )
    return token


def tester_for(conn, token: str | None) -> dict:
    if not token:
        raise AuthError("not signed in")
    row = conn.execute(
        """SELECT t.* FROM trial.login l JOIN trial.tester t USING (tester_id)
            WHERE l.token_hash = %s AND l.expires_at > now() AND t.active""",
        (_hash(token),),
    ).fetchone()
    if row is None:
        raise AuthError("session unknown or expired, or tester switched off")
    return row


def sign_out(conn, token: str) -> None:
    conn.execute("DELETE FROM trial.login WHERE token_hash = %s", (_hash(token),))


def set_active(conn, tester_id: int, active: bool) -> None:
    with conn.transaction():
        conn.execute("UPDATE trial.tester SET active = %s WHERE tester_id = %s", (active, tester_id))
        if not active:
            conn.execute("DELETE FROM trial.login WHERE tester_id = %s", (tester_id,))
