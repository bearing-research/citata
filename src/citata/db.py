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
# Run in this order; the optional search indexes come last. selftest.sql only runs in tests.
SCHEMA_FILES = ("kb.sql", "upgrades.sql", "search.sql")
# Optional search indexes, each needing an extension on the server: bm25.sql (pg_textsearch, for bm25:<name>
# corpora) and pg_search.sql (ParadeDB, for pdb:<name>).
OPTIONAL_FILES = {"bm25": "bm25.sql", "pg_search": "pg_search.sql"}
# The schema the upgrades start from: what `citata init` made at the first release with upgrades (December 2026).
# A database made earlier must be rebuilt by loading its files again; one made at the baseline but before the
# upgrades table is recognised by the newest column the baseline added (BASELINE_MARK).
BASELINE = "baseline"
BASELINE_MARK = ("version", "ledger_ref")
# Schema upgrades after the baseline, in the order they run: schema/upgrades/<name>.sql (see the README there).
UPGRADES: tuple[str, ...] = ("chinese_word_splitters",)
UPGRADE_LOCK = 0x6369_7461_7461  # advisory lock key: one `citata upgrade` at a time


class SchemaOutOfDate(Exception):
    """The database's schema upgrades are not the code's: run `citata upgrade`, or deploy the newer code."""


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


def install_schema(
    conn: psycopg.Connection[Any], schema_dir: Path = SCHEMA_DIR, pg_search: bool = False, bm25: bool = False
) -> None:
    """Create the kb schema in an empty database (the same files `psql -f` would run), and record it as having the
    baseline and every upgrade, since the schema files already hold them. With bm25 or pg_search, also that optional
    index (`add_search`; needs the extension on the server)."""
    optional = [k for k, on in (("bm25", bm25), ("pg_search", pg_search)) if on]
    with conn.transaction():
        for name in SCHEMA_FILES + tuple(OPTIONAL_FILES[k] for k in optional):
            conn.execute((schema_dir / name).read_text())  # ty: ignore[no-matching-overload]
        for name in (BASELINE, *UPGRADES):
            conn.execute("INSERT INTO kb.schema_upgrade (name) VALUES (%s)", (name,))


class SearchIndexExists(Exception):
    """The optional search index asked for is already in the database."""


def add_search(conn: psycopg.Connection[Any], kind: str, schema_dir: Path = SCHEMA_DIR) -> None:
    """Add an optional search index (`bm25` or `pg_search`, see OPTIONAL_FILES) to a database that has the kb
    schema. Its corpora are then switched to it by changing their tokenizer and running `citata reindex`."""
    table = {"bm25": "kb.search_bm25", "pg_search": "kb.search_text"}[kind]
    if conn.execute("SELECT to_regclass(%s) IS NOT NULL AS h", (table,)).fetchone()["h"]:  # ty: ignore[not-subscriptable]
        raise SearchIndexExists(f"the database already has {table}")
    with conn.transaction():
        conn.execute((schema_dir / OPTIONAL_FILES[kind]).read_text())  # ty: ignore[no-matching-overload]


def applied(conn: psycopg.Connection[Any]) -> list[str] | None:
    """The upgrades recorded in the database, in the order applied; None where there is no kb schema or no record
    of upgrades yet."""
    if conn.execute("SELECT to_regclass('kb.schema_upgrade') AS t").fetchone()["t"] is None:  # ty: ignore[not-subscriptable]
        return None
    rows = conn.execute("SELECT name FROM kb.schema_upgrade ORDER BY seq").fetchall()
    return [r["name"] for r in rows]


def pending(conn: psycopg.Connection[Any], upgrades: tuple[str, ...] | None = None) -> list[str]:
    """The upgrades this code has that the database lacks, in order. Raises SchemaOutOfDate where the database has
    upgrades this code does not know (it was upgraded by newer code) or has no kb schema at all."""
    upgrades = UPGRADES if upgrades is None else upgrades
    done = applied(conn)
    if done is None:
        if conn.execute("SELECT to_regclass('kb.version') AS t").fetchone()["t"] is None:  # ty: ignore[not-subscriptable]
            raise SchemaOutOfDate("the database has no kb schema: run citata init")
        table, column = BASELINE_MARK
        has = conn.execute(
            """SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'kb' AND table_name = %s AND column_name = %s""",
            (table, column),
        ).fetchone()
        if not has:
            raise SchemaOutOfDate(
                f"the database was made before kb.{table}.{column}, before upgrades began: rebuild it by loading "
                "its files again"
            )
        return [BASELINE, *upgrades]
    unknown = [n for n in done if n != BASELINE and n not in upgrades]
    if unknown:
        raise SchemaOutOfDate(
            f"the database has upgrades this code does not know ({', '.join(unknown)}): deploy newer code"
        )
    return [n for n in (BASELINE, *upgrades) if n not in done]


def check_current(conn: psycopg.Connection[Any]) -> None:
    """Raise SchemaOutOfDate unless the database has exactly the code's upgrades (for the servers at start-up)."""
    if todo := pending(conn):
        raise SchemaOutOfDate(f"the database lacks schema upgrades ({', '.join(todo)}): run citata upgrade")


def upgrade(
    conn: psycopg.Connection[Any], schema_dir: Path = SCHEMA_DIR, upgrades: tuple[str, ...] | None = None
) -> list[str]:
    """Apply the missing upgrades in order, each in its own transaction with its record, and return their names.
    A database made before the upgrades table gets it, and is recorded as at the baseline if it has the baseline's
    newest column; an older one is refused (rebuild it by loading its files again)."""
    upgrades = UPGRADES if upgrades is None else upgrades
    if not conn.autocommit:
        raise ValueError("upgrade needs an autocommit connection: each upgrade commits in its own transaction")
    conn.execute("SELECT pg_advisory_lock(%s)", (UPGRADE_LOCK,))
    try:
        todo = pending(conn, upgrades)  # refuses a database older than the baseline
        if BASELINE in todo:
            with conn.transaction():
                conn.execute((schema_dir / "upgrades.sql").read_text())  # ty: ignore[no-matching-overload]
                conn.execute("INSERT INTO kb.schema_upgrade (name) VALUES (%s)", (BASELINE,))
        for name in todo:
            if name == BASELINE:
                continue
            with conn.transaction():
                conn.execute((schema_dir / "upgrades" / f"{name}.sql").read_text())  # ty: ignore[no-matching-overload]
                conn.execute("INSERT INTO kb.schema_upgrade (name) VALUES (%s)", (name,))
        return todo
    finally:
        try:
            conn.execute("SELECT pg_advisory_unlock(%s)", (UPGRADE_LOCK,))
        except psycopg.Error:
            pass  # the connection broke (and with it the lock): the upgrade's own error is the one to see
