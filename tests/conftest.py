"""Shared fixtures. The rule: a fixture used by more than one test file lives here; one used by a single file
lives in that file. Whatever a fixture opens (a connection, a database, an environment variable) it closes,
drops or restores.

Paths: `texts` (the texts written for the tests, in tests/texts).
Server: `pg_server` (see below), `make_db` (a new empty database per call, all dropped at the end of the session).
Object store: every test runs with CITATA_OBJECTS set to one store for the session; `store` gives a test its own,
empty one.
Databases: `empty_db` (a fresh database with the schema), `conn` (a connection to it), `law_conn` (the same with
the corpus `law`: cjk_bigram, legal_zh, confirmation and dates on), `load_dam` (loads a test regulation into
`law` as work DAM), `kb`, `kb_bm25` and `kb_pdb` (loaded knowledge bases shared by read-only tests), `service` (a Service
for a database and a date), `web_app` (the read API and MCP endpoint as a started test client).
Ingestion ledger: `ledger` (a vestigo ledger in `empty_db`'s database, schema `ledger`, guards installed, its bytes in
the test's own directory; CITATA_LEDGER and CITATA_DSN point at them), `web_files` (a directory served over HTTP on
localhost: `web_files.put(name, bytes)` returns the URL).

Where the PostgreSQL server comes from is set by CITATA_TEST_DB:

- `container`: a throwaway server started with testcontainers from CITATA_TEST_IMAGE, removed at the end of the
  session. Needs Docker. By default the image is built from deploy/postgres (PostgreSQL 18 with pg_textsearch, so
  the bm25 tests run too; the first build downloads and compiles the extension). With ParadeDB's image
  (paradedb/paradedb:0.27.2-pg18) the pg_search tests run instead.
- `server`: the server libpq finds (PGHOST, PGPORT, PGUSER, PGPASSWORD); CITATA_TEST_ADMIN_DSN names the database
  to connect to for CREATE DATABASE (default: dbname=postgres). Set CITATA_TEST_PG_SEARCH=1 if it has pg_search.

The bm25 tests run wherever the server has pg_textsearch loaded (`bm25`); elsewhere they are skipped.
- unset: `server` if PGHOST or CITATA_TEST_ADMIN_DSN is set, else `container` if Docker answers, else `server`.
"""

from __future__ import annotations

import datetime as dt
import http.server
import os
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from vestigo.store import ArtifactStore

from citata import load, provenance
from citata.db import connect, install_schema
from citata.service import Service, Session

TEXTS = Path(__file__).parent / "texts"  # for the session fixtures below; tests use the `texts` fixture
DEPLOY_POSTGRES = Path(__file__).parent.parent / "deploy" / "postgres"
IMAGE = os.environ.get("CITATA_TEST_IMAGE", "")  # empty: build deploy/postgres
DAM_TITLE = "示例档案管理办法"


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
    where = f"container {IMAGE or 'built from deploy/postgres'}" if MODE == "container" else "server found by libpq"
    return f"citata: PostgreSQL from {where}; pg_search tests {'on' if PG_SEARCH else 'off'}"


@pytest.fixture(scope="session")
def pg_server():
    """Start the container if the session uses one, and point libpq (and so psql and the subprocesses of the
    end-to-end tests) at it through the PG* variables. Yields the DSN to connect to for CREATE DATABASE."""
    if MODE == "server":
        yield os.environ.get("CITATA_TEST_ADMIN_DSN", "dbname=postgres")
        return
    from contextlib import ExitStack

    from testcontainers.community.postgres import PostgresContainer
    from testcontainers.core.image import DockerImage

    with ExitStack() as stack:
        image = IMAGE
        if not image:
            built = DockerImage(path=DEPLOY_POSTGRES, tag="citata-postgres:test", clean_up=False)
            image = str(stack.enter_context(built))
        pg = stack.enter_context(
            PostgresContainer(image, username="postgres", password="citata", dbname="postgres", driver=None)
        )
        mp = stack.enter_context(pytest.MonkeyPatch.context())
        mp.setenv("PGHOST", pg.get_container_host_ip())
        mp.setenv("PGPORT", str(pg.get_exposed_port(5432)))
        mp.setenv("PGUSER", "postgres")
        mp.setenv("PGPASSWORD", "citata")
        yield "dbname=postgres"


# ----------------------------------------------------------------------------------------------- paths


@pytest.fixture(scope="session")
def texts() -> Path:
    """The directory of the texts written for the tests."""
    return TEXTS


# ----------------------------------------------------------------------------------------------- databases


@pytest.fixture(scope="session")
def make_db(pg_server) -> Iterator[Callable[[], str]]:
    """Make a new empty database and return its DSN. Every database made is dropped at the end of the session."""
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


@pytest.fixture
def empty_db(make_db) -> str:
    """A fresh database with the schema (without pg_search), for a test that writes."""
    dsn = make_db()
    with connect(dsn) as c:
        install_schema(c)
    return dsn


@pytest.fixture
def conn(empty_db) -> Iterator[psycopg.Connection[Any]]:
    """A connection to `empty_db`."""
    with connect(empty_db) as c:
        yield c


@pytest.fixture
def law_conn(conn) -> psycopg.Connection[Any]:
    """`conn`, with the corpus `law` (cjk_bigram, legal_zh, confirmation and effective dates on)."""
    load.add_corpus(conn, "law", "Test regulations", "zh", "cjk_bigram", "legal_zh")
    return conn


def _load_dam(conn, file: str = "law_v1.txt", version_date: dt.date = dt.date(2024, 12, 1), corpus="law", **kw):
    return load.load_version(conn, corpus, "DAM", DAM_TITLE, TEXTS / file, version_date, **kw)


@pytest.fixture
def load_dam():
    """Load a test regulation into a corpus (default `law`) as work DAM: `load_dam(conn, "law_v2.txt",
    date, effective_from=...)`. Returns what `load.load_version` returns."""
    return _load_dam


# ----------------------------------------------------------------------------------------------- object store


@pytest.fixture(scope="session", autouse=True)
def session_store(tmp_path_factory) -> Iterator[Path]:
    """One object store for the whole session, so no test writes to ./objects."""
    path = tmp_path_factory.mktemp("objects")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CITATA_OBJECTS", str(path))
        yield path


@pytest.fixture
def store(tmp_path, monkeypatch) -> Path:
    """An empty object store of the test's own (CITATA_OBJECTS points at it for the test)."""
    path = tmp_path / "objects"
    monkeypatch.setenv("CITATA_OBJECTS", str(path))
    return path


# ----------------------------------------------------------------------------------------------- services


@pytest.fixture
def service() -> Iterator[Callable[..., Service]]:
    """Make a Service: `service(db, as_of, groups=(), person="tester", session_id="s1")`, where db is a DSN (a
    connection is opened, and closed after the test) or an open connection."""
    opened: list[psycopg.Connection[Any]] = []

    def make(db, as_of: dt.date = dt.date(2025, 6, 30), groups=(), person="tester", session_id="s1") -> Service:
        if isinstance(db, str):
            opened.append(connect(db))
            db = opened[-1]
        return Service(db, Session(person=person, as_of=as_of, groups=tuple(groups), session_id=session_id))

    yield make
    for c in opened:
        c.close()


@pytest.fixture
def web_app() -> Iterator[Callable[[], Any]]:
    """Start the web app (`citata.web.app()`, its pool and MCP endpoint) as a test client: `web_app()`, after the
    environment (CITATA_DSN, ...) is set. Each client is stopped after the test."""
    from fastapi.testclient import TestClient

    from citata.web import app

    started: list[TestClient] = []

    def make() -> TestClient:
        started.append(TestClient(app()).__enter__())
        return started[-1]

    yield make
    for c in reversed(started):
        c.__exit__(None, None, None)


# ----------------------------------------------------------------------------------------------- knowledge bases


@pytest.fixture(scope="session")
def kb(make_db) -> str:
    """A loaded knowledge base, shared by read-only tests:
    law: a test regulation in two versions (in force 2025-01-01, then 2026-07-01), confirmed;
    std: a test building standard; DAM and SECRET 第四条 are named 档案移交时限条款; paper: a Markdown paper in a corpus without dates or confirmation;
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
        dam = {"issuer": "测试机关", "doc_type": "办法"}
        _load_dam(conn, "law_v1.txt", dt.date(2024, 12, 1), effective_from=dt.date(2025, 1, 1), **dam)
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        _load_dam(conn, "law_v2.txt", dt.date(2026, 5, 1), **dam)
        load.confirm(conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
        std = (TEXTS / "standard.txt", dt.date(2025, 3, 1))
        load.load_version(conn, "std", "WH1", "示例仓储建筑设计标准", *std, effective_from=dt.date(2025, 6, 1))
        load.confirm(conn, "WH1", dt.date(2025, 3, 1), "librarian")
        paper = (TEXTS / "paper.md", dt.date(2025, 1, 1))
        load.load_version(conn, "paper", "OB2025", "A short paper written for the tests", *paper)
        secret = (TEXTS / "law_v1.txt", dt.date(2024, 12, 1))
        load.load_version(conn, "restricted", "SECRET", "内部示例规定", *secret, effective_from=dt.date(2025, 1, 1))
        load.confirm(conn, "SECRET", dt.date(2024, 12, 1), "librarian")
        load.add_relation(conn, "interprets", "WH1@2025-03-01#3.1.2", "DAM@2024-12-01#第六条")
        load.add_synonym(conn, "law", "电子档案", "数字档案", "librarian")
        names = [
            ("DAM", "第四条", "档案移交时限条款", "测试用名称表"),
            ("SECRET", "第四条", "档案移交时限条款", "测试用名称表"),
            ("OB2025", "Results", "Book Storage", "a list written for the tests"),
        ]
        load.add_names(conn, names, "librarian")
        conn.execute(
            """INSERT INTO kb.external_link (system, object_kind, object_id, provision_id, added_by)
               SELECT 'checker', 'rule', 'R-17', p.provision_id, 'librarian'
                 FROM kb.provision p JOIN kb.version v USING (version_id) JOIN kb.work w USING (work_id)
                WHERE w.cite_key = 'WH1' AND p.path = '3.1.2'"""
        )
    return dsn


@pytest.fixture(scope="session")
def bm25(pg_server) -> bool:
    """Whether the server has pg_textsearch and loads it at start, so bm25:<name> corpora can be made."""
    with psycopg.connect(pg_server, autocommit=True) as c:
        row = c.execute(
            """SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_textsearch')
                      AND current_setting('shared_preload_libraries') LIKE '%pg_textsearch%'"""
        ).fetchone()
    return bool(row and row[0])


@pytest.fixture(scope="session")
def kb_bm25(make_db, bm25) -> str:
    """A knowledge base ranked by pg_textsearch: the test regulation in two versions in a bm25:cjk_bigram corpus,
    and the test paper in a bm25:english one. Only where the server has pg_textsearch (`bm25`)."""
    if not bm25:
        pytest.skip("needs pg_textsearch (the image in deploy/postgres)")
    dsn = make_db()
    with connect(dsn) as conn:
        install_schema(conn, bm25=True)
        load.add_corpus(conn, "law", "Test regulations", "zh", "bm25:cjk_bigram", "legal_zh")
        load.add_corpus(
            conn,
            "paper",
            "Test papers",
            "en",
            "bm25:english",
            "headings",
            needs_confirmation=False,
            has_effective_dates=False,
        )
        paper = (TEXTS / "paper.md", dt.date(2025, 1, 1))
        load.load_version(conn, "paper", "OB2025", "A short paper written for the tests", *paper)
        _load_dam(conn, "law_v1.txt", dt.date(2024, 12, 1), effective_from=dt.date(2025, 1, 1), doc_type="办法")
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        _load_dam(conn, "law_v2.txt", dt.date(2026, 5, 1), doc_type="办法")
        load.confirm(conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
        load.add_synonym(conn, "law", "电子档案", "数字档案", "librarian")
    return dsn


@pytest.fixture(scope="session")
def kb_pdb(make_db) -> str:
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
            corpus = f"paper_{tok}"
            load.add_corpus(
                conn,
                corpus,
                f"Papers ({tok})",
                "en",
                f"pdb:{tok}",
                "headings",
                needs_confirmation=False,
                has_effective_dates=False,
            )
            paper = (TEXTS / "paper.md", dt.date(2025, 1, 1))
            load.load_version(conn, corpus, f"OB_{tok.upper()}", "A short paper written for the tests", *paper)
        _load_dam(conn, "law_v1.txt", dt.date(2024, 12, 1), effective_from=dt.date(2025, 1, 1), doc_type="办法")
        load.confirm(conn, "DAM", dt.date(2024, 12, 1), "librarian")
        _load_dam(conn, "law_v2.txt", dt.date(2026, 5, 1), doc_type="办法")
        load.confirm(conn, "DAM", dt.date(2026, 5, 1), "librarian", effective_from=dt.date(2026, 7, 1))
        load.add_synonym(conn, "law", "电子档案", "数字档案", "librarian")
    return dsn


# ----------------------------------------------------------------------------------------------- ingestion ledger


@pytest.fixture
def ledger(empty_db, tmp_path, monkeypatch) -> Iterator[ArtifactStore]:
    """A vestigo ledger beside `empty_db`'s schema (schema `ledger`), with its guards; CITATA_DSN and CITATA_LEDGER
    point at it for the test, as the command line reads them."""
    monkeypatch.setenv("CITATA_DSN", empty_db)
    monkeypatch.setenv(provenance.LEDGER_ENV, str(tmp_path / "ledger"))
    monkeypatch.delenv(provenance.SCHEMA_ENV, raising=False)
    store = provenance.open_ledger(create=True)
    provenance.install_guards(store)
    yield store
    store.close()


class _Files(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args) -> None:  # noqa: A002 - the base class's name
        pass


@pytest.fixture
def web_files(tmp_path) -> Iterator[Any]:
    """Files served over HTTP from a directory of the test's own: `web_files.put("a.html", b"...")` returns its
    URL; `web_files.url(path)` the URL of any path (a missing one answers 404)."""
    root = tmp_path / "www"
    root.mkdir()
    handler = lambda *a, **kw: _Files(*a, directory=str(root), **kw)  # noqa: E731
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}/"

    class Web:
        def url(self, path: str) -> str:
            return base + path

        def put(self, name: str, data: bytes) -> str:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data)
            return base + name

    yield Web()
    server.shutdown()
    server.server_close()
    thread.join()
