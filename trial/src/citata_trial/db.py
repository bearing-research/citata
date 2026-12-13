"""The trial app's database. Connections are autocommit; writes that belong together use conn.transaction()."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = Path(__file__).resolve().parent / "schema.sql"


def connect(dsn: str) -> psycopg.Connection[Any]:
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=True)  # ty: ignore[invalid-argument-type]


POOL_TIMEOUT = 10.0  # seconds to wait for a connection: a database that is down fails a request soon, not after 30


def pool(dsn: str, max_size: int, name: str) -> ConnectionPool:
    """A pool of connections like connect()'s, not yet open (open it where the app starts, close it where it stops).
    A connection is checked before it is lent, so one the server dropped is replaced, not handed out."""
    return ConnectionPool(
        dsn,
        min_size=1,
        max_size=max_size,
        timeout=POOL_TIMEOUT,
        kwargs={"row_factory": dict_row, "autocommit": True},
        check=ConnectionPool.check_connection,
        open=False,
        name=name,
    )


def install(conn: psycopg.Connection[Any]) -> None:
    """Create or bring up to date the trial schema (the file is idempotent)."""
    conn.execute(SCHEMA.read_text())  # ty: ignore[no-matching-overload]
