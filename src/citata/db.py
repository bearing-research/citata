"""Database connection. The connection string comes from CITATA_DSN, or libpq's own PG* variables if it is unset.
Keep passwords in .env (ignored by git) and run with `uv run --env-file .env ...`."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

# The SQL ships inside the package, so `citata init` works from an installed wheel as well as from a checkout.
SCHEMA_DIR = Path(__file__).resolve().parent / "schema"
# Run in this order; pg_search.sql is optional and comes last. selftest.sql only runs in tests.
SCHEMA_FILES = ("kb.sql", "search.sql")


def connect(dsn: str | None = None, autocommit: bool = True) -> psycopg.Connection[Any]:
    """Autocommit by default: each read stands alone, and writes that belong together use conn.transaction()."""
    dsn = dsn if dsn is not None else os.environ.get("CITATA_DSN", "")
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=autocommit)  # ty: ignore[invalid-argument-type]


def install_schema(conn: psycopg.Connection[Any], schema_dir: Path = SCHEMA_DIR, pg_search: bool = False) -> None:
    """Create the kb schema in an empty database (the same files `psql -f` would run). With pg_search, also the
    optional ParadeDB index (needs the extension on the server)."""
    for name in SCHEMA_FILES + (("pg_search.sql",) if pg_search else ()):
        conn.execute((schema_dir / name).read_text())  # ty: ignore[no-matching-overload]
