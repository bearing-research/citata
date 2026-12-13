"""The trial app's database. Connections are autocommit; writes that belong together use conn.transaction()."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

SCHEMA = Path(__file__).resolve().parent / "schema.sql"


def connect(dsn: str) -> psycopg.Connection[Any]:
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=True)  # ty: ignore[invalid-argument-type]


def install(conn: psycopg.Connection[Any]) -> None:
    """Create or bring up to date the trial schema (the file is idempotent)."""
    conn.execute(SCHEMA.read_text())  # ty: ignore[no-matching-overload]
