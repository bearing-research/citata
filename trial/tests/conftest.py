"""Shared fixtures. A PostgreSQL 18 container (testcontainers) holds a citata knowledge base with one invented
regulation and, per test, a fresh trial database. A fixture used by more than one test file lives here; whatever
a fixture opens it closes or drops."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest
from citata import load
from citata.db import connect as kb_connect
from citata.db import install_schema
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic_ai.models import Model
from testcontainers.community.postgres import PostgresContainer

from citata_trial import auth
from citata_trial.config import Settings
from citata_trial.db import connect, install
from citata_trial.web import create_app

TEXTS = Path(__file__).parent / "texts"
AS_OF = dt.date(2025, 1, 1)
DAM = "示例档案管理办法"


@pytest.fixture(scope="session")
def pg() -> Iterator[str]:
    """Admin DSN of a throwaway PostgreSQL 18 server."""
    with PostgresContainer("postgres:18", driver=None) as c:
        yield c.get_connection_url()


@pytest.fixture(scope="session")
def make_db(pg: str) -> Iterator[Callable[[], str]]:
    made: list[str] = []

    def make() -> str:
        name = "t_" + uuid.uuid4().hex[:12]
        with psycopg.connect(pg, autocommit=True) as c:
            c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        made.append(name)
        return pg.rsplit("/", 1)[0] + "/" + name

    yield make
    with psycopg.connect(pg, autocommit=True) as c:
        for name in made:
            c.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def kb_dsn(make_db, tmp_path_factory) -> Iterator[str]:
    """A citata database with corpus `law` and the invented regulation DAM, confirmed: the version in force since
    2024, and an earlier one, in force from 2020, which gave fifteen days where the later gives thirty."""
    dsn = make_db()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CITATA_OBJECTS", str(tmp_path_factory.mktemp("objects")))
        with kb_connect(dsn) as conn:
            install_schema(conn)
            load.add_corpus(conn, "law", "测试法规", "zh", "cjk_bigram", "legal_zh")
            earlier = tmp_path_factory.mktemp("texts") / "law_v0.txt"
            text = (TEXTS / "law_v1.txt").read_text(encoding="utf-8")
            assert "三十日" in text
            earlier.write_text(text.replace("三十日", "十五日"), encoding="utf-8")
            day = dt.date(2020, 1, 1)
            load.load_version(conn, "law", "DAM", DAM, earlier, day, effective_from=day)
            load.confirm(conn, "DAM", day, "librarian")
            load.load_version(
                conn, "law", "DAM", DAM, TEXTS / "law_v1.txt", dt.date(2024, 1, 1), effective_from=dt.date(2024, 1, 1)
            )
            load.confirm(conn, "DAM", dt.date(2024, 1, 1), "librarian")
        yield dsn


@pytest.fixture
def settings(make_db, kb_dsn) -> Settings:
    dsn = make_db()
    with connect(dsn) as conn:
        install(conn)
    citata = shutil.which("citata", path=str(Path(sys.executable).parent))
    assert citata, "the citata command is not installed in this environment"
    return Settings(
        trial_dsn=dsn,
        kb_dsn=kb_dsn,
        as_of=AS_OF,
        model="scripted",
        daily_limit=3,
        citata_cmd=citata,
        secure_cookies=False,
        base_url="http://testserver",
    )


@pytest.fixture
def trial_conn(settings) -> Iterator[psycopg.Connection]:
    with connect(settings.trial_dsn) as conn:
        yield conn


class Client(TestClient):
    """A TestClient that a test may close itself (to stop the app) before the fixture does."""

    closed = False

    def __exit__(self, *exc) -> None:
        if not self.closed:
            self.closed = True
            super().__exit__(*exc)


@pytest.fixture
def signed_in(settings, trial_conn) -> Iterator[Callable[..., TestClient]]:
    """signed_in(model=None, name='张三', admin=False, settings=None): a TestClient signed in as a new tester (on other
    settings if given). Closed at the end."""
    clients: list[TestClient] = []
    base = settings

    def make(
        model: Model | None = None, name: str = "张三", admin: bool = False, settings: Settings | None = None
    ) -> TestClient:
        t = auth.add_tester(trial_conn, name, admin)
        code = auth.invite(trial_conn, t["tester_id"])
        client = Client(create_app(settings or base, model))
        client.__enter__()
        clients.append(client)
        r = client.post(f"/invite/{code}", follow_redirects=False)
        assert r.status_code == 303, r.text
        client.tester = t  # ty: ignore[missing-attribute]
        return client

    yield make
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def grab() -> Callable[[str, str], str]:
    """grab(pattern, page): the first group of the pattern's first match in the page; fails the test if none."""

    def find(pattern: str, page: str) -> str:
        m = re.search(pattern, page)
        assert m, f"{pattern!r} not in the page"
        return m.group(1)

    return find


@pytest.fixture
def wait() -> Callable[..., str]:
    """wait(client, question_id, timeout=60): the question's page once no answer is running."""

    def until_done(c, qid: int, timeout: float = 60) -> str:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            page = c.get(f"/q/{qid}").text
            if "data-poll" not in page:
                return page
            time.sleep(0.3)
        raise AssertionError("the answer did not finish")

    return until_done
