"""Database connection. The connection string comes from CITATA_DSN, or libpq's own PG* variables if it is unset.
Keep passwords in .env (ignored by git) and run with `uv run --env-file .env ...`."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

# The SQL ships inside the package, so `citata init` works from an installed wheel as well as from a checkout.
SCHEMA_DIR = Path(__file__).resolve().parent / "schema"
# Run in this order; pg_search.sql is optional and comes last. selftest.sql only runs in tests.
SCHEMA_FILES = ("kb.sql", "search.sql")


def connect(dsn: str | None = None, autocommit: bool = True) -> psycopg.Connection[Any]:
    """Autocommit by default: each read stands alone, and writes that belong together use conn.transaction()."""
    dsn = dsn if dsn is not None else os.environ.get("CITATA_DSN", "")
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=autocommit)  # ty: ignore[invalid-argument-type]


POOL_TIMEOUT = (
    10.0  # seconds a request waits for a free connection: a database that is down fails it soon, not after 30
)


def statement_timeout() -> str:
    """How long one statement of the servers may run (CITATA_STATEMENT_TIMEOUT, a PostgreSQL duration such as 30s or
    500ms; 0 for no limit). A search that would take longer is cancelled and the request fails, instead of holding a
    connection. Loads and other commands are not limited."""
    value = os.environ.get("CITATA_STATEMENT_TIMEOUT", "30s").strip()
    if not re.fullmatch(r"\d+\s*(us|ms|s|min|h|d)?", value):
        raise ValueError(f"CITATA_STATEMENT_TIMEOUT: not a PostgreSQL duration: {value!r}")
    return value.replace(" ", "")


def pool(dsn: str | None = None, max_size: int | None = None) -> ConnectionPool:
    """Connections for the servers, like connect()'s, with the statement time limit, not yet open: open it where
    the server starts and close it where it stops. CITATA_DB_POOL (default 10) is the most connections one server
    process holds; each uvicorn worker has its own pool. A connection is checked before it is lent, so one the
    database dropped is replaced, not handed out."""
    dsn = dsn if dsn is not None else os.environ.get("CITATA_DSN", "")
    if max_size is None:
        raw = os.environ.get("CITATA_DB_POOL", "10").strip()
        if not raw.isdigit() or int(raw) < 1:
            raise ValueError(f"CITATA_DB_POOL: not a whole number of at least 1: {raw!r}")
        max_size = int(raw)
    limit = statement_timeout()

    def configure(conn: psycopg.Connection[Any]) -> None:
        # SET, not the connection's `options`, which would replace any the DSN or PGOPTIONS give
        conn.execute(f"SET statement_timeout = '{limit}'")  # ty: ignore[no-matching-overload]

    return ConnectionPool(
        dsn,
        min_size=1,
        max_size=max_size,
        timeout=POOL_TIMEOUT,
        kwargs={"row_factory": dict_row, "autocommit": True, "application_name": "citata"},
        configure=configure,
        check=ConnectionPool.check_connection,
        open=False,
        name="citata",
    )


def install_schema(conn: psycopg.Connection[Any], schema_dir: Path = SCHEMA_DIR, pg_search: bool = False) -> None:
    """Create the kb schema in an empty database (the same files `psql -f` would run). With pg_search, also the
    optional ParadeDB index (needs the extension on the server)."""
    for name in SCHEMA_FILES + (("pg_search.sql",) if pg_search else ()):
        conn.execute((schema_dir / name).read_text())  # ty: ignore[no-matching-overload]
