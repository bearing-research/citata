"""The knowledge base, read through citata's own Service as the tester (citata's access log shows their code).
Nothing here writes to the citata database except citata's access log."""

from __future__ import annotations

import datetime as dt
from collections.abc import Generator
from contextlib import contextmanager

from citata.service import NotFound, Service, Session
from psycopg_pool import ConnectionPool

__all__ = ["KB", "NotFound"]

LANGUAGES_TIMEOUT = 2.0  # seconds the language lookup waits for a connection


class KB:
    """citata's Service over a pool of connections to its database (the app opens and closes the pool)."""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    @contextmanager
    def service(self, person: str, as_of: dt.date, timeout: float | None = None) -> Generator[Service]:
        with self.pool.connection(timeout=timeout) as conn:
            yield Service(conn, Session(person=person, as_of=as_of))

    def search(self, person: str, as_of: dt.date, query: str, limit: int = 10) -> dict:
        with self.service(person, as_of) as svc:
            return svc.search_provisions(query, None, None, limit)

    def get(self, person: str, as_of: dt.date, ref: str) -> dict:
        """Raises NotFound when the reference does not resolve to one provision."""
        with self.service(person, as_of) as svc:
            return svc.read_provision(ref)

    def languages(self) -> list[str]:
        """The languages of the corpora everyone may read (no group), for choosing the app's language."""
        # asked on the way into any page: when citata is down, give up soon, not after the pool's full wait
        with self.service("trial-app", dt.date.today(), LANGUAGES_TIMEOUT) as svc:
            return [c["language"] for c in svc.corpora()]

    def undated(self, person: str) -> list[str]:
        """The titles of the readable corpora without effective dates, whose latest version is found for any day."""
        with self.service(person, dt.date.today()) as svc:
            return [c["title"] for c in svc.corpora() if not c["has_effective_dates"]]

    def contents(self, person: str, as_of: dt.date) -> dict:
        """Each readable corpus with the documents in force on as_of."""
        with self.service(person, as_of) as svc:
            return svc.list_contents()

    def check(self, person: str, as_of: dt.date, ref: str, quote: str | None) -> dict:
        with self.service(person, as_of) as svc:
            return svc.check_quote(ref, quote, as_of)
