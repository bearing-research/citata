"""Fixtures. Every database test runs in a fresh database made from src/citata/schema/, dropped afterwards.

Where the PostgreSQL server comes from is set by CITATA_TEST_DB:

- `container`: a throwaway server started with testcontainers from CITATA_TEST_IMAGE (default ParadeDB's PostgreSQL 18
  image, so the pg_search tests run too), removed at the end of the session. Needs Docker.
- `server`: the server libpq finds (PGHOST, PGPORT, PGUSER, PGPASSWORD); CITATA_TEST_ADMIN_DSN names the database
  to connect to for CREATE DATABASE (default: dbname=postgres). Set CITATA_TEST_PG_SEARCH=1 if it has pg_search.
- unset: `server` if PGHOST or CITATA_TEST_ADMIN_DSN is set, else `container` if Docker answers, else `server`.

The texts in tests/texts were written for the tests."""

from __future__ import annotations

import datetime as dt
import os
import uuid
from pathlib import Path

import psycopg
import pytest

from citata import load
from citata.db import connect, install_schema

TEXTS = Path(__file__).parent / "texts"
IMAGE = os.environ.get("CITATA_TEST_IMAGE", "paradedb/paradedb:0.27.2-pg18")


def _docker_answers() -> bool:
    try:
        import docker

        docker.from_env(timeout=3).ping()
    except Exception:
        return False
    return True


def _mode() -> str:
    mode = os.environ.get("CITATA_TEST_DB", "")
    if mode in ("server", "container"):
        return mode
    if mode:
        raise pytest.UsageError(f"CITATA_TEST_DB must be 'server' or 'container', not {mode!r}")
    if os.environ.get("PGHOST") or os.environ.get("CITATA_TEST_ADMIN_DSN"):
        return "server"
    return "container" if _docker_answers() else "server"


MODE = _mode()
# Whether the server has ParadeDB pg_search; the pg_search tests are skipped otherwise.
PG_SEARCH = os.environ.get("CITATA_TEST_PG_SEARCH", "").lower() in ("1", "true", "yes") or (
    MODE == "container" and "paradedb" in IMAGE
)


def pytest_report_header(config) -> str:
    where = f"container {IMAGE}" if MODE == "container" else "server found by libpq"
    return f"citata: PostgreSQL from {where}; pg_search tests {'on' if PG_SEARCH else 'off'}"


@pytest.fixture(scope="session")
def pg_server():
    """Start the container if the session uses one, and point libpq (and so psql and the subprocesses of the
    end-to-end tests) at it through the PG* variables. Yields the DSN to connect to for CREATE DATABASE."""
    if MODE == "server":
        yield os.environ.get("CITATA_TEST_ADMIN_DSN", "dbname=postgres")
        return
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer(IMAGE, username="postgres", password="citata", dbname="postgres", driver=None) as pg:
        env = {
            "PGHOST": pg.get_container_host_ip(),
            "PGPORT": str(pg.get_exposed_port(5432)),
            "PGUSER": "postgres",
            "PGPASSWORD": "citata",
        }
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            yield "dbname=postgres"
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


@pytest.fixture(scope="session")
def make_db(pg_server):
    made = []

    def make() -> str:
        name = f"citata_test_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(pg_server, autocommit=True) as c:
            c.execute(f"CREATE DATABASE {name}")  # ty: ignore[no-matching-overload]
        made.append(name)
        return f"dbname={name}"

    yield make
    with psycopg.connect(pg_server, autocommit=True) as c:
        for name in made:
            c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")  # ty: ignore[no-matching-overload]


@pytest.fixture(scope="session", autouse=True)
def objects(tmp_path_factory):
    os.environ["CITATA_OBJECTS"] = str(tmp_path_factory.mktemp("objects"))


@pytest.fixture
def empty_db(make_db):
    dsn = make_db()
    with connect(dsn) as conn:
        install_schema(conn)
    return dsn


@pytest.fixture(scope="session")
def kb(make_db):
    """A loaded knowledge base, shared by read-only tests:
    law: a test regulation in two versions (in force 2025-01-01, then 2026-07-01), confirmed;
    std: a test building standard; paper: a Markdown paper in a corpus without dates or confirmation;
    restricted: a corpus only the group 'legal' may read."""
    dsn = make_db()
    with connect(dsn) as conn:
        install_schema(conn)
        load.add_corpus(conn, "law", "Test regulations", "zh", "cjk_bigram", "legal_zh")
        load.add_corpus(conn, "std", "Test standards", "zh", "cjk_bigram", "decimal")
        load.add_corpus(
            conn,
            "paper",
            "Test papers",
            "en",
            "pg:english",
            "headings",
            needs_confirmation=False,
            has_effective_dates=False,
        )
        load.add_corpus(conn, "restricted", "Restricted", "zh", "cjk_bigram", "legal_zh", read_rule="legal")
        load.load_version(
            conn,
            "law",
            "DAM",
            "示例档案管理办法",
            TEXTS / "law_v1.txt",
            dt.date(2024, 12, 1),
            effective_from=dt.date(2025, 1, 1),
            issuer="测试机关",
            doc_type="办法",
        )
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        load.load_version(
            conn,
            "law",
            "DAM",
            "示例档案管理办法",
            TEXTS / "law_v2.txt",
            dt.date(2026, 5, 1),
            issuer="测试机关",
            doc_type="办法",
        )
        load.confirm(conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
        load.load_version(
            conn,
            "std",
            "WH1",
            "示例仓储建筑设计标准",
            TEXTS / "standard.txt",
            dt.date(2025, 3, 1),
            effective_from=dt.date(2025, 6, 1),
        )
        load.confirm(conn, "WH1", dt.date(2025, 3, 1), "librarian")
        load.load_version(
            conn, "paper", "OB2025", "A short paper written for the tests", TEXTS / "paper.md", dt.date(2025, 1, 1)
        )
        load.load_version(
            conn,
            "restricted",
            "SECRET",
            "内部示例规定",
            TEXTS / "law_v1.txt",
            dt.date(2024, 12, 1),
            effective_from=dt.date(2025, 1, 1),
        )
        load.confirm(conn, "SECRET", dt.date(2024, 12, 1), "librarian")
        load.add_relation(conn, "interprets", "WH1@2025-03-01#3.1.2", "DAM@2024-12-01#第六条")
        load.add_synonym(conn, "law", "电子档案", "数字档案", "librarian")
        p = conn.execute("""SELECT p.provision_id FROM kb.provision p JOIN kb.version v USING (version_id)
                             JOIN kb.work w USING (work_id) WHERE w.cite_key = 'WH1' AND p.path = '3.1.2'""").fetchone()
        assert p is not None
        conn.execute(
            """INSERT INTO kb.external_link (system, object_kind, object_id, provision_id, added_by)
                        VALUES ('checker', 'rule', 'R-17', %s, 'librarian')""",
            (p["provision_id"],),
        )
    return dsn


@pytest.fixture(scope="session")
def kb_bm25(make_db):
    """A knowledge base on the pg_search backend: the test regulation in two versions, in a corpus tokenised with
    jieba (pdb:jieba), and the test paper in corpora on the icu and english fields. Only where the server has
    pg_search (a ParadeDB container, or CITATA_TEST_PG_SEARCH=1)."""
    if not PG_SEARCH:
        pytest.skip("needs ParadeDB pg_search (a ParadeDB container, or CITATA_TEST_PG_SEARCH=1)")
    dsn = make_db()
    with connect(dsn) as conn:
        install_schema(conn, pg_search=True)
        load.add_corpus(conn, "law", "Test regulations", "zh", "pdb:jieba", "legal_zh")
        for tok in ("icu", "english"):
            load.add_corpus(
                conn,
                f"paper_{tok}",
                f"Papers ({tok})",
                "en",
                f"pdb:{tok}",
                "headings",
                needs_confirmation=False,
                has_effective_dates=False,
            )
            load.load_version(
                conn,
                f"paper_{tok}",
                f"OB_{tok.upper()}",
                "A short paper written for the tests",
                TEXTS / "paper.md",
                dt.date(2025, 1, 1),
            )
        load.load_version(
            conn,
            "law",
            "DAM",
            "示例档案管理办法",
            TEXTS / "law_v1.txt",
            dt.date(2024, 12, 1),
            effective_from=dt.date(2025, 1, 1),
            doc_type="办法",
        )
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        load.load_version(
            conn, "law", "DAM", "示例档案管理办法", TEXTS / "law_v2.txt", dt.date(2026, 5, 1), doc_type="办法"
        )
        load.confirm(conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
        load.add_synonym(conn, "law", "电子档案", "数字档案", "librarian")
    return dsn
